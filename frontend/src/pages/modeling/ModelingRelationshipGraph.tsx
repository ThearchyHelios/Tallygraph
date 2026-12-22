import { useMemo, useState } from 'react'
import { AlertTriangle, CheckCircle2, Eye, GitFork, Layers, List, Sparkles } from 'lucide-react'
import type { ModelingCandidate, ModelingRelationshipGraph } from '../../api/modeling'

interface Props {
  graph: ModelingRelationshipGraph
  candidates: ModelingCandidate[]
  canViewTechnical: boolean
  onSelectCandidate?: (cand: ModelingCandidate) => void
}

const KIND_META: Record<string, { label: string; col: number; color: string }> = {
  metric: { label: '业务指标', col: 0, color: 'var(--accent)' },
  entity: { label: '业务对象', col: 1, color: 'var(--ok)' },
  event_binding: { label: '关联事件流', col: 2, color: 'var(--warn)' },
}

const EPISTEMIC_LABEL: Record<string, string> = {
  math_identity: '数学构成关系',
  statistical_association: '统计关联（非因果）',
  field_confirmed_cause: '现场已确认原因',
  business_rule: '业务核算规则',
  data_mapping: '业务对象映射',
}

export function ModelingRelationshipGraphView({
  graph,
  candidates,
  canViewTechnical,
  onSelectCandidate,
}: Props) {
  const [viewMode, setViewMode] = useState<'graph' | 'list'>(() => (graph.nodes.length > 18 ? 'list' : 'graph'))
  const [selectedKey, setSelectedKey] = useState<string | null>(graph.nodes[0]?.candidate_key ?? null)

  const candByKey = useMemo(() => {
    const m = new Map<string, ModelingCandidate>()
    for (const c of candidates) m.set(c.candidate_key, c)
    return m
  }, [candidates])

  // Lay out nodes cleanly in 3 semantic columns: Metrics -> Business Objects -> Events
  const positioned = useMemo(() => {
    const cols: Record<number, typeof graph.nodes> = { 0: [], 1: [], 2: [] }
    for (const n of graph.nodes) {
      const col = KIND_META[n.kind]?.col ?? 0
      cols[col].push(n)
    }
    const maxRows = Math.max(cols[0].length, cols[1].length, cols[2].length, 1)
    const rowH = 74
    const svgH = Math.max(240, maxRows * rowH + 64)
    const colX = [16, 286, 556]
    const nodeW = 208
    const nodeH = 52
    const map = new Map<string, { x: number; y: number; node: (typeof graph.nodes)[number] }>()
    for (const cIdx of [0, 1, 2]) {
      cols[cIdx].forEach((n, rIdx) => {
        map.set(n.id, { x: colX[cIdx], y: 42 + rIdx * rowH, node: n })
      })
    }
    return { map, svgH, nodeW, nodeH, colX }
  }, [graph])

  const selectedCand = selectedKey ? candByKey.get(selectedKey) ?? null : null

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-xs text-dim">
          <GitFork size={14} className="text-accent" />
          <span>
            点击任意指标、业务对象或关系查看原文依据、验证适用范围与状态（共 <b className="tnum text-fg">{graph.nodes.length}</b> 个业务节点 ·{' '}
            <b className="tnum text-fg">{graph.edges.length}</b> 条关系）
          </span>
        </div>
        <div className="flex items-center gap-1 rounded-lg border bg-panel p-0.5 text-2xs">
          <button
            type="button"
            onClick={() => setViewMode('graph')}
            className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 ${
              viewMode === 'graph' ? 'bg-[var(--accent)] text-white font-medium' : 'text-dim hover:text-fg'
            }`}
          >
            <Layers size={12} />
            关系图视图
          </button>
          <button
            type="button"
            onClick={() => setViewMode('list')}
            className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 ${
              viewMode === 'list' ? 'bg-[var(--accent)] text-white font-medium' : 'text-dim hover:text-fg'
            }`}
          >
            <List size={12} />
            列表视图（适合大范围）
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        {/* Main Graph or List Canvas */}
        <div className="lg:col-span-2 rounded-xl border bg-panel p-4 overflow-x-auto">
          {graph.nodes.length === 0 ? (
            <div className="py-12 text-center text-xs text-dim">
              尚未发现业务关系，请先在「资料导入与自动发现」上传文档并执行联合分析。
            </div>
          ) : viewMode === 'graph' ? (
            <svg
              viewBox={`0 0 780 ${positioned.svgH}`}
              className="w-full h-auto"
              role="img"
              aria-label="企业业务指标、对象与事件关系图"
            >
              {/* Column Headings */}
              {[
                { x: positioned.colX[0], text: '业务指标与构成因子' },
                { x: positioned.colX[1], text: '核心业务对象' },
                { x: positioned.colX[2], text: '关联异常事件流（非因果）' },
              ].map((h) => (
                <text key={h.text} x={h.x} y={20} fill="var(--text-dim)" fontSize={12} fontWeight={600}>
                  {h.text}
                </text>
              ))}

              {/* Edges */}
              {graph.edges.map((e) => {
                const s = positioned.map.get(e.source)
                const t = positioned.map.get(e.target)
                if (!s || !t) return null
                const sameCol = Math.abs(s.x - t.x) < 10
                const x1 = sameCol ? s.x : s.x + positioned.nodeW
                const y1 = s.y + positioned.nodeH / 2
                const x2 = t.x
                const y2 = t.y + positioned.nodeH / 2
                const d = sameCol
                  ? `M ${x1} ${y1} C ${x1 - 30} ${y1}, ${x2 - 30} ${y2}, ${x2} ${y2}`
                  : `M ${x1} ${y1} C ${(x1 + x2) / 2} ${y1}, ${(x1 + x2) / 2} ${y2}, ${x2} ${y2}`
                const stroke =
                  e.epistemic_type === 'math_identity'
                    ? 'var(--accent)'
                    : e.epistemic_type === 'statistical_association'
                      ? 'var(--warn)'
                      : 'var(--border)'
                return (
                  <g
                    key={e.id}
                    className="cursor-pointer"
                    onClick={() => {
                      setSelectedKey(e.candidate_key)
                      const c = candByKey.get(e.candidate_key)
                      if (c) onSelectCandidate?.(c)
                    }}
                  >
                    <path
                      d={d}
                      fill="none"
                      stroke={stroke}
                      strokeWidth={selectedKey === e.candidate_key ? 2.6 : 1.6}
                      strokeDasharray={e.epistemic_type === 'statistical_association' ? '5 4' : undefined}
                      opacity={0.85}
                    />
                  </g>
                )
              })}

              {/* Nodes */}
              {graph.nodes.map((n) => {
                const pos = positioned.map.get(n.id)
                if (!pos) return null
                const active = selectedKey === n.candidate_key
                const meta = KIND_META[n.kind] ?? KIND_META.metric
                const badgeColor =
                  n.verification_status === 'verified'
                    ? 'var(--ok)'
                    : n.verification_status === 'failed'
                      ? 'var(--err)'
                      : 'var(--warn)'
                return (
                  <g
                    key={n.id}
                    className="cursor-pointer"
                    onClick={() => {
                      setSelectedKey(n.candidate_key)
                      const c = candByKey.get(n.candidate_key)
                      if (c) onSelectCandidate?.(c)
                    }}
                  >
                    <rect
                      x={pos.x}
                      y={pos.y}
                      width={positioned.nodeW}
                      height={positioned.nodeH}
                      rx={10}
                      fill="var(--bg-elev)"
                      stroke={active ? 'var(--accent)' : 'var(--border-strong)'}
                      strokeWidth={active ? 2 : 1.2}
                    />
                    <rect x={pos.x} y={pos.y} width={5} height={positioned.nodeH} rx={2} fill={meta.color} />
                    <text x={pos.x + 14} y={pos.y + 21} fill="var(--text)" fontSize={12} fontWeight={600}>
                      {n.label.length > 14 ? `${n.label.slice(0, 14)}…` : n.label}
                    </text>
                    <text x={pos.x + 14} y={pos.y + 39} fill="var(--text-dim)" fontSize={10}>
                      {meta.label} · {n.status === 'published' ? '已发布' : n.status === 'verified' ? '已核验' : '候选'}
                    </text>
                    <circle cx={pos.x + positioned.nodeW - 14} cy={pos.y + 16} r={4.5} fill={badgeColor} />
                  </g>
                )
              })}
            </svg>
          ) : (
            <div className="divide-y text-xs">
              {graph.edges.map((e) => (
                <button
                  key={e.id}
                  type="button"
                  onClick={() => setSelectedKey(e.candidate_key)}
                  className={`flex w-full items-center justify-between gap-3 py-2.5 px-2 text-left hover:bg-hover/40 ${
                    selectedKey === e.candidate_key ? 'bg-accent/10' : ''
                  }`}
                >
                  <div className="min-w-0">
                    <div className="font-medium text-fg">
                      {e.source.replace(/^\w+:/, '')} → {e.target.replace(/^\w+:/, '')}
                    </div>
                    <div className="text-2xs text-dim">{e.relation_label}</div>
                  </div>
                  <span className="shrink-0 whitespace-nowrap rounded-full border px-2 py-0.5 text-[11px] text-dim">
                    {e.verification_status === 'verified' ? '已校验' : e.verification_status === 'failed' ? '校验未通过' : '待核验'}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>

        {/* Selected Node / Edge Provenance & Scope Inspector */}
        <div className="rounded-xl border bg-panel p-4 text-xs flex flex-col gap-3">
          <div className="flex items-center justify-between">
            <h3 className="font-semibold text-fg flex items-center gap-1.5">
              <Eye size={14} className="text-accent" />
              业务关系依据与适用范围
            </h3>
          </div>
          {selectedCand ? (
            <>
              <div>
                <div className="text-sm font-semibold text-fg">{selectedCand.label}</div>
                <div className="mt-1 flex flex-wrap gap-1.5">
                  <span className="rounded-full border bg-elev px-2 py-0.5 text-[11px] text-dim whitespace-nowrap">
                    {EPISTEMIC_LABEL[selectedCand.epistemic_type] ?? selectedCand.epistemic_type}
                  </span>
                  <span
                    className="rounded-full border px-2 py-0.5 text-[11px] font-medium whitespace-nowrap"
                    style={{
                      color:
                        selectedCand.verification_status === 'verified'
                          ? 'var(--ok)'
                          : selectedCand.verification_status === 'failed'
                            ? 'var(--err)'
                            : 'var(--warn)',
                    }}
                  >
                    {selectedCand.verification_status === 'verified' ? (
                      <span className="inline-flex items-center gap-1">
                        <CheckCircle2 size={11} /> 已通过独立校验
                      </span>
                    ) : selectedCand.verification_status === 'failed' ? (
                      <span className="inline-flex items-center gap-1">
                        <AlertTriangle size={11} /> 校验失败
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1">
                        <Sparkles size={11} /> 候选待核验
                      </span>
                    )}
                  </span>
                </div>
              </div>

              <p className="rounded-lg bg-elev/50 p-2.5 text-fg leading-relaxed">
                {String(selectedCand.payload.business_summary ?? '业务语义描述由文档与数据目录联合提取。')}
              </p>

              {selectedCand.applicable_scope && Object.keys(selectedCand.applicable_scope).length > 0 && (
                <div className="rounded-lg border p-2.5 text-2xs">
                  <div className="font-semibold text-fg">验证适用范围限制</div>
                  <p className="mt-1 text-dim">
                    {String(
                      selectedCand.applicable_scope.scope_restriction ??
                        JSON.stringify(selectedCand.applicable_scope),
                    )}
                  </p>
                </div>
              )}

              <div>
                <div className="mb-1 text-2xs font-semibold text-dim">来源追溯（原文与探查依据）</div>
                <div className="flex flex-col gap-1.5">
                  {selectedCand.provenance.length === 0 ? (
                    <span className="text-2xs text-faint">暂无来源记录</span>
                  ) : (
                    selectedCand.provenance.map((p, idx) => (
                      <div key={idx} className="rounded-md border bg-elev/30 p-2 text-2xs">
                        <div className="font-medium text-fg">
                          {p.doc_title} · <span className="text-dim">{p.version_label} · {p.location}</span>
                        </div>
                        {p.excerpt && <p className="mt-0.5 text-dim">{p.excerpt}</p>}
                      </div>
                    ))
                  )}
                </div>
              </div>

              {canViewTechnical && selectedCand.payload.technical ? (
                <details className="rounded-lg border bg-elev/20 p-2.5 text-2xs">
                  <summary className="cursor-pointer font-medium text-dim">技术映射详情（仅授权搭建者可见）</summary>
                  <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-all mono text-[11px] text-dim">
                    {JSON.stringify(selectedCand.payload.technical, null, 2)}
                  </pre>
                </details>
              ) : null}
            </>
          ) : (
            <p className="text-dim">点击左侧任意节点或连线查看业务说明、原文依据与验证结论。</p>
          )}
        </div>
      </div>
    </div>
  )
}
