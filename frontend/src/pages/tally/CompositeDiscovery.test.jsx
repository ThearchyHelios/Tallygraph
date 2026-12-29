import { expect, test } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { CompositeDiscovery } from './CompositeDiscovery'
import { DiscoveryEvidence } from './DiscoveryEvidence'
import { TemporalRecord } from './Temporal'
import { factsOf, packetCommand } from './LearnSelection'

const period = { start: '2026-01-01', end: '2026-01-03' }
const stamp = '2026-01-03T00:00:00Z'
const dag = { parent_release_id: 'total', nodes: [
  { release_id: 'sales', name: '营业额', version: 2, has_local_facts: true, references: {} },
  { release_id: 'total', name: '合计', version: 1, has_local_facts: true, references: { a: 'sales', b: 'sales' } },
] }
const closure = {
  period, minimum_achieved_level: 'L2', parent_has_local_facts: true, parent_local_achieved_level: 'L2',
  dependencies: [{ release_id: 'sales', version: 2, parent_total: '60', unit: '元', achieved_level: 'L3',
    latest_closed_watermark: stamp, source_pins: { private: 'not-for-display' } }],
  incomplete_watermarks: ['total'], common_watermark: null,
}
const axes = { common_axes: [{ term_id: 'region', label: '地区', origin: 'direct_fact' }],
  criterion: '各事实共同可用', rejected_axes: [{ term_id: 'month', reason: '绑定不完整' }] }
const render = value => renderToStaticMarkup(<DiscoveryEvidence value={value} />)

test('an incomplete hybrid root stays visible even when every child is closed', () => {
  const panel = render({ dag, watermark_closure: closure, reused_child_aliases: { 'total:b': 'sales' } })
  for (const label of ['营业额 · v2', '已复用', '最低保障 L2', '共同水位未闭合', '父指标本地事实', stamp, '60元'])
    expect(panel).toContain(label)
  expect(panel).not.toContain('最早闭合水位')
  expect(panel).not.toContain('not-for-display')
  expect(render({ dag })).toContain('缺少共同水位凭据')
})

test('distinguishes a closed target from an incomplete reference and a read-free preview', () => {
  const panel = render({ dag, watermark_closure: { ...closure, incomplete_watermarks: [],
    common_watermark: stamp, parent_local_watermark: stamp }, reference_watermark_closure: closure })
  for (const label of ['参照期', '最早闭合水位', '共同水位未闭合']) expect(panel).toContain(label)
  const preview = renderToStaticMarkup(<DiscoveryEvidence value={{ dag }} preview />)
  expect(preview).toContain('执行后核对')
  expect(preview).not.toContain('未闭合')
})

test('explains method rejection, plan truncation, observation reuse and axis exclusion', () => {
  const panel = render({ analysis_plan: {
    goal: { goal: 'multi_dim_discover', max_query_cost: 20 }, explored_nodes: 3, explored_cost: 1,
    selected_steps: [{ step_id: '1', operation: 'C02', method_id: 'grouped_read', groups: ['region'],
      estimated_cost: 0, reused_observations: [{ observation_id: 'previous', side: 'reference' }] }],
    rejected_methods: [{ operation: 'C07', method_id: 'shapley', reason: '缺少同版因子' }],
    complete: false, unexplored_branches: ['下钻分支'], pruned_dominated: [],
  }, axis_discovery: axes })
  for (const text of ['已选择的方法', '读取分组', '参照期', '规划已截断', '下钻分支', '缺少同版因子', '地区', '绑定不完整'])
    expect(panel).toContain(text)
})

test('global zero can hide opposing contributions and never implies causation or exhaustive search', () => {
  const search = { unit: '元', total_cells: 2, complete: false, marginal_cancellation_reserved: 1, visited: 3,
    searched_axes: [['region']], unvisited_axes: [['region', 'shop']], cutoff_ties: 0, scope_disclosure: '范围有限',
    candidates: [
      { candidate_id: 'all', cells: [0, 1], predicate: { region: 'E' }, labels: ['东区'], global_net: '0',
        abs_upper_bound: '100', cancellation_ratio: '1', rank: 2, reserved_for_cancellation: true },
      ...['50', '-50'].map((net, i) => ({ candidate_id: String(i), cells: [i], predicate: { shop: String(i) },
        labels: ['网店', '门店'].slice(i), global_net: net, abs_upper_bound: '50', cancellation_ratio: '0', rank: 1 })),
    ] }
  const panel = render({ search, axis_discovery: axes })
  for (const text of ['已检查范围内', '对向切片', '抵消保留', '全局净贡献', '绝对贡献上界', '100元', '+50元', '−50元',
    '排名不代表因果关系', '不可直接相加']) expect(panel).toContain(text)
  expect(render({ search: { ...search, complete: true } })).not.toContain('仅在已检查范围内')
})

test('no local control is invented for a pure signed composite', () => {
  const option = { id: 'one', index: 0, label: '合计', items: [], execution: { composite: true, semantic_projection: {} } }
  const item = { id: 'study', revision: 1, progress: { registration: {
    issue_id: 'issue', version: 'v', status: 'open', actions: ['register'], options: [option],
  } } }
  const packet = { study_id: 'study', head_revision: 1, selected_variant_index: 0, period, packet_id: 'review',
    actor_id: 'me', authority_digest: 'permission', evidence_digest: 'trial', option_digest: 'option',
    semantic_projection: { combined_digest: 'projection' }, achieved_assurance: 'L2', exceptions: [],
    recommended_roster: { mode: 'L2_batch_control', source_id: 'child', table: 'days', row_count: 2, content_digest: 'batch' } }
  const signature = { semantics: true, authority: true, dispositions: {} }
  expect(factsOf(option)).toEqual([])
  expect(packetCommand(item, packet, signature)?.fact_controls).toEqual({})
  option.execution.fact = { fact_id: 'local' }
  expect(packetCommand(item, packet, signature)).toBeUndefined()
})

test('a paused release is never offered for analysis', () => {
  const panel = renderToStaticMarkup(<CompositeDiscovery releases={[{ active: true, graph_format: 'tallygraph/2', paused: true }]} />)
  expect(panel).toContain('没有可用于分析')
})

test('the explorer previews an approved composite before offering an execution action', () => {
  const release = { release_id: 'total', name: '合计', version: 1, graph_format: 'tallygraph/2', active: true,
    composite: true, calendar: { zone: 'UTC', cutoff: '00:00:00', closed_through: '2026-01-02' },
    formula: true, formulas: { a: { label: '金额', op: 'metric_ref', inputs: [] } } }
  const panel = renderToStaticMarkup(<CompositeDiscovery releases={[release]} />)
  for (const text of ['已发布指标', '分析目标', '固定版本引用', '预览分析计划', '最多检查的候选数', '2026-01-03'])
    expect(panel).toContain(text)
  expect(panel).not.toContain('确认并执行')
})

test('history displays the same dependency evidence next to offline verification', () => {
  const result = { kind: 'analysis_v2', dag, watermark_closure: closure,
    analysis: { edition: 'tae.graph/3.0.0', views: {}, status: 'complete', checks: [] }, displayed_rows: [],
    parent_total: '120', assurance: { claim_limits: [], achieved_level: 'L2' } }
  const panel = renderToStaticMarkup(<TemporalRecord result={result} />)
  for (const text of ['tae.graph/3.0.0', '复核原件', '固定版本依赖', '共同水位未闭合']) expect(panel).toContain(text)
})

const formulaResult = {
  kind: 'analysis_v2', parent_total: '60', displayed_rows: [],
  analysis_plan: {
    goal: { goal: 'formula_decompose', max_query_cost: 12 }, explored_nodes: 3, explored_cost: 2,
    complete: true, rejected_methods: [], pruned_dominated: [],
    selected_steps: [{ step_id: '1', operation: 'C07', method_id: 'shapley', groups: [],
      estimated_cost: 2, reused_observations: [] }],
  },
  analysis: {
    edition: 'tae.graph/3.0.0', views: { C07: { method: 'shapley' } }, status: 'complete', checks: [],
    claims: [
      { kind: 'C01', limit: '仅适用于已核实的期间。' },
      { kind: 'C07', limit: '因子分配仅解释算术变化，不证明因果。' },
      { kind: 'C07', limit: '  因子分配仅解释算术变化，不证明因果。  ' },
      { kind: 'C07', limit: '   ' }, { kind: 'C04', limit: '' },
    ],
  },
  assurance: { claim_limits: ['仅适用于已核实的期间。'], achieved_level: 'L2' },
}

test.each(['temporal', 'discovery'])('%s shows each formula claim limit once even on success', component => {
  const panel = component === 'temporal' ? renderToStaticMarkup(<TemporalRecord result={formulaResult} />)
    : render(formulaResult)
  if (component === 'temporal') expect(panel).toContain('分析完成')
  expect(panel).toContain('分解公式 · 分析计划')
  const visible = panel.replace(/<details\b[^>]*>[\s\S]*?<\/details>/g, '')
  for (const { limit } of formulaResult.analysis.claims.slice(0, 2)) {
    expect(visible).toContain(limit)
    expect(panel.split(limit)).toHaveLength(2)
  }
  expect(visible).not.toMatch(/<p>\s*<\/p>/)
})
