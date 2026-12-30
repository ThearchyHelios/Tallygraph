// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { AttributionWaterfall, BiTemporalBridge, BudgetMeters, CancellationTornado, MetricDagGraph } from './index'
import { Breakdown, Summary, Views } from '../Views'
import { GraphResult, TemporalQuery } from '../Temporal'
import { ResultView } from '../ResultView'

const period = { start: '2026-01-01', end: '2026-01-08' }
const instant = '2026-01-08T00:00:00Z'
const steps = [
  { label: '华东', value: '25', detail: '零售渠道' },
  { label: '华北', value: '-10' },
  { label: '西南', value: '5' },
]
const release = {
  name: '营业额', release_id: 'sales', version: 2, basis: '财务月报', unit: '元', format: 'number', digits: 2,
  active: true, operations: ['C02', 'C04', 'C05', 'C09', 'C10'], uses: ['restate', 'investigation', 'report', 'monitor', 'workflow'],
  measures: {}, formulas: {}, paths: [], references: {}, calendar: { zone: 'UTC', cutoff: '00:00' },
  dimensions: { region: { label: '地区' } }, hypotheses: { sales: { subject: 'region' } }, supports_as_of: true,
}
const view = {
  method: 'additive/1', unit: '元', total: '20', positive: '30', negative: '-10', offset: '10',
  numeric_error: '0', unassigned: '0', rows: steps.map(({ label, value }, i) => ({
    labels: [label], base: ['50', '30', '20'][i], target: ['75', '20', '25'][i], net: value,
  })),
}
const point = {
  id: 'target', side: 'target', parent: { value: '120' }, window: { ...period, zone: 'UTC' },
  groups: [], cells: [], receipts: [{ query: 'receipt-data' }],
}
const comparison = {
  label: '实际变化', kind: 'actual', target: 'target', reference: 'base', base: '100', current: '120',
  value: '20', unit: '元', favorability: 1,
}
const result = {
  kind: 'analysis', id: 'analysis-id', created_at: instant, expires_at: instant, release, tier: 'formal', trust_label: 'L3',
  owned: true, notices: [], action_id: 'action-id', fingerprint: 'record-digest',
  replay: { manifest: { edition: 'method-digest' } }, request: { period, filters: [], operations: ['C05'] },
  observations: { target: point, base: { ...point, id: 'base', side: 'reference', parent: { value: '100' },
    window: { start: '2025-12-25', end: '2026-01-01', zone: 'UTC' } } },
  analysis: { comparison, views: { C05: view }, checks: [], claims: [{ kind: 'C05', id: 'claim-id' }],
    options: { groups: [], players: 'direct' } },
}
const restatement = {
  status: 'verified', method: 'bitemporal.symmetric/1', unit: '个百分点', period, as_of_before: instant,
  as_of_after: '2026-01-09T00:00:00Z', original_reported: '100/3', current_restated: '140/3',
  total_delta: '40/3', data_revision_delta: '-5/3', qualification_and_rule_delta: '15',
}
const dag = { parent_release_id: 'total', nodes: [
  { name: '本期总额', version: 3, release_id: 'total', references: { a: 'sales', b: 'sales' } },
  { name: '营业额', version: 2, release_id: 'sales', references: {}, has_local_facts: true },
] }
const closure = {
  minimum_achieved_level: 'L2', incomplete_watermarks: [], common_watermark: instant, period,
  dependencies: [{ release_id: 'sales', achieved_level: 'L2', latest_closed_watermark: instant,
    source_pins: { secret: 'not-for-display' } }],
}
const search = { unit: '元', certified_cells: [{ members: ['private_group'] }], candidates: [
  { candidate_id: 'all', predicate: { region: 'E' }, labels: ['东区'], global_net: '0', abs_upper_bound: '100',
    reserved_for_cancellation: true },
  ...['50', '-50'].map((net, i) => ({ candidate_id: String(i), predicate: { shop: String(i) },
    labels: [['电商', '门店'][i]], global_net: net, abs_upper_bound: '50' })),
] }
const budget = [
  { label: '轮次', used: 1, limit: 5 }, { label: '查询次数', used: 8, limit: 10 },
  { label: '读取行数', used: 950, limit: 1000, unit: '行' }, { label: '模型调用', used: 3 },
]

let root, host
const mount = async element => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  await act(async () => root.render(element))
}
afterEach(async () => {
  if (root) await act(async () => root.unmount())
  host?.remove()
  root = host = undefined
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})
const click = async text => act(async () => {
  const button = [...host.querySelectorAll('button')].find(node => node.textContent.trim() === text)
  button.click()
})
function render(element) {
  const node = document.createElement('div')
  node.innerHTML = renderToStaticMarkup(element)
  return node
}

test('the five SVG charts have stable SSR output, names and titles, including repeated instances', () => {
  const charts = <>
    <AttributionWaterfall unit="元" items={steps} />
    <BiTemporalBridge value={restatement} levelUnit="%" />
    <MetricDagGraph dag={dag} />
    <CancellationTornado search={search} axisLabels={new Map()} />
    <BudgetMeters items={budget} />
  </>
  const both = <>{charts}{charts}</>
  expect(renderToStaticMarkup(both)).toEqual(renderToStaticMarkup(both))
  const node = render(both)
  const ids = [...node.querySelectorAll('[id]')].map(element => element.id)
  expect(new Set(ids).size).toBe(ids.length)
  const chartsSvg = node.querySelectorAll('svg')
  expect(chartsSvg.length).toBeGreaterThanOrEqual(10)
  for (const svg of chartsSvg) {
    expect(svg.getAttribute('role')).toBe('img')
    expect(svg.getAttribute('aria-label')).toBeTruthy()
    expect(svg.querySelector('title')?.textContent).toBeTruthy()
  }
  expect(node.innerHTML).not.toMatch(/NaN|Infinity|private_group|not-for-display/)
})

test('plots exact fractions too large for floating point, decimals and all-zero datasets without invalid SVG', () => {
  const large = '1' + '0'.repeat(350)
  const values = [{ label: '批发', value: large + '/2' + large.slice(1) }, { label: '零售', value: '-0.25' }]
  const node = render(<AttributionWaterfall unit="元" items={values} />)
  expect(node.textContent).toContain('+0.5元')
  expect(node.textContent).toContain('−0.25元')
  const zero = render(<AttributionWaterfall unit="元" items={[{ label: '持平', value: '0' }]} />)
  expect(zero.textContent).toContain('持平0元')
  expect(node.innerHTML + zero.innerHTML).not.toMatch(/NaN|Infinity/)
})

test('bridge steps start at the preceding endpoint and support keyboard and pointer inspection', async () => {
  await mount(<AttributionWaterfall unit="元" items={steps} baseValue="100" targetValue="120" />)
  const rects = [...host.querySelectorAll('svg rect')]
  expect(rects).toHaveLength(5)
  expect(host.querySelectorAll('.tg-bridge-link')).toHaveLength(4)
  const top = index => Number(rects[index].getAttribute('y'))
  const bottom = index => top(index) + Number(rects[index].getAttribute('height'))
  expect(bottom(1)).toBeCloseTo(top(0))
  expect(top(2)).toBeCloseTo(top(1))
  expect(bottom(3)).toBeCloseTo(bottom(2))
  expect(top(4)).toBeCloseTo(top(3))
  const buttons = host.querySelectorAll('button')
  await act(async () => buttons[1].focus())
  expect(host.querySelector('output').textContent).toContain('零售渠道')
  await act(async () => buttons[2].dispatchEvent(new Event('pointerover', { bubbles: true })))
  expect(host.querySelector('output').textContent).toContain('−10元')
})

test('only the visualization combines long tails, including cancelling fractions beyond float precision', async () => {
  const values = [...Array(11).fill('0'), '9007199254740993/3', '-9007199254740992/3', '1/6']
  const rows = values.map((net, i) => ({ labels: ['分组 ' + (i + 1)], net, base: '0', target: net }))
  await mount(<Breakdown r={release} view={{ ...view, rows, total: '1/2' }} />)
  expect(host.querySelectorAll('figure button')).toHaveLength(12)
  expect(host.querySelector('figure').textContent).toContain('其他 (3 项)+0.5元')
  expect(host.querySelectorAll('tbody tr')).toHaveLength(14)
  expect(host.querySelector('tbody tr:last-child th').textContent).toBe('分组 14')
  expect(host.querySelector('[title="9007199254740993/3"]')).toBeTruthy()
  for (const text of ['相互抵消', '合计', '未分配', '数值残差']) expect(host.textContent).toContain(text)
  await click('仅明细表')
  expect(host.querySelector('figure')).toBeNull()
  expect(host.querySelectorAll('tbody tr')).toHaveLength(14)
  await click('图表 + 明细')
  expect(host.querySelectorAll('.tg-bridge-link')).toHaveLength(0)
})

test('C06 uses server rate, mix and entry totals and scales percentage levels only once', () => {
  const ratio = { ...view, method: 'ratio.entry_net/1', unit: '个百分点', center: '9/40',
    components: ['people', 'visits'], totals: { rate: '3', mix: '-1', entry: '3' }, total: '5', rows: [], groups: ['region'] }
  const analysis = { ...result.analysis, views: { C06: ratio },
    comparison: { ...comparison, base: '1/5', current: '1/4', unit: '个百分点', value: '5' } }
  const node = render(<Views result={{ ...result, release: { ...release, unit: '%', format: 'percent' }, analysis }} />)
  expect([...node.querySelectorAll('figure button')].map(b => b.textContent)).toEqual([
    '参照值20%', '组内表现+3个百分点', '构成变化−1个百分点', '进入与退出+3个百分点', '本期值25%',
  ])
})

test('C07 labels formula players and preserves the independent-view warning', () => {
  const formula = { ...view, method: 'formula.shapley/1', players: 'direct',
    rows: [{ label: '单价', key: 'price', base: '12', target: '16', net: '20' }] }
  const node = render(<Breakdown view={formula} r={release} />)
  expect(node.querySelector('figure').textContent).toContain('单价+20元')
  expect(node.textContent).toContain('不能再与维度贡献相加')
})

test('restatement distinguishes levels from changes and renders a nonnumeric gap even with stale values', () => {
  const node = render(<BiTemporalBridge value={restatement} levelUnit="%" />)
  for (const text of ['33.33%', '46.67%', '−1.6667个百分点', '+15个百分点', '+13.3333个百分点'])
    expect(node.textContent).toContain(text)
  const insufficient = { ...restatement, status: 'insufficient_evidence', uncertain_items: ['来源未闭合'] }
  const gap = render(<BiTemporalBridge value={insufficient} levelUnit="%" />)
  expect(gap.textContent).toContain('证据不足')
  expect(gap.textContent).toContain('来源未闭合')
  expect(gap.textContent).not.toMatch(/差额|\d/)
  expect(gap.querySelector('rect, [role=img]')).toBeNull()
})

test('dependency edges match reused aliases, and hybrid parents need their own watermark', () => {
  const incomplete = { ...closure, parent_has_local_facts: true, parent_local_achieved_level: 'L3' }
  const node = render(<MetricDagGraph dag={dag} closure={incomplete} reusedAliases={{ 'total:b': 'sales' }} />)
  expect(node.querySelectorAll('[marker-end]')).toHaveLength(2)
  expect(node.querySelectorAll('[marker-end][stroke-dasharray]')).toHaveLength(1)
  for (const label of ['已复用', '本地事实', 'L2 未闭合', 'L2 已闭合']) expect(node.textContent).toContain(label)
  expect(node.innerHTML).not.toMatch(/secret|source_pins|not-for-display/)
  const preview = render(<MetricDagGraph dag={dag} preview reusedAliases={{ 'total:b': 'other' }} />)
  expect(preview.textContent).toContain('执行后核对')
  expect(preview.textContent).not.toMatch(/未闭合|已复用/)
})

test('shared dependencies remain a single node and a missing child prevents a closed parent', () => {
  const nested = { ...dag, nodes: [
    { ...dag.nodes[0], references: { direct: 'sales', branch: 'stores' } },
    { name: '门店收入', version: 1, release_id: 'stores', references: { x: 'sales', y: 'sales' } },
    dag.nodes[1],
  ] }
  const node = render(<MetricDagGraph dag={nested} closure={closure}
    reusedAliases={{ 'stores:x': 'sales', 'stores:y': 'sales' }} />)
  const labels = [...node.querySelectorAll('svg text')].map(text => text.textContent)
  expect(labels.filter(text => text === '营业额 · v2')).toHaveLength(1)
  expect(labels).toContain('L2 未闭合')
  expect(labels).toContain('已复用')
  expect(node.querySelectorAll('[marker-end]')).toHaveLength(3)
})

test('a zero net can have a full hatched bound, with opposing bars on opposite sides of the same axis', () => {
  const node = render(<CancellationTornado search={search} axisLabels={new Map([['region', '地区']])} />)
  const [all, up, down] = node.querySelectorAll('li')
  expect(all.textContent).toContain('抵消保留')
  expect(all.textContent).toContain('地区 · 东区')
  expect(all.querySelector('svg > rect').getAttribute('width')).toBe('48%')
  expect(all.querySelector('svg > rect').getAttribute('fill')).toMatch(/^url\(#/)
  expect(up.querySelector('svg > rect').getAttribute('x')).toBe('50%')
  expect(down.querySelector('svg > rect').getAttribute('x')).toBe('26%')
  expect(node.innerHTML).not.toContain('private_group')
})

test('budget meter thresholds and ARIA values handle exhausted, over-limit and unbounded usage', () => {
  const node = render(<BudgetMeters items={[...budget, { label: '受限', used: 11, limit: 10 },
    { label: '无额度', used: 0, limit: 0 }]} />)
  const bars = node.querySelectorAll('[role=progressbar]')
  expect(bars).toHaveLength(4)
  expect([...bars].map(bar => bar.closest('[data-state]').dataset.state)).toEqual(['normal', 'warn', 'danger', 'danger'])
  expect(bars[1].getAttribute('aria-valuetext')).toContain('80%')
  expect(bars[2].getAttribute('aria-valuenow')).toBe('950')
  expect(bars[2].getAttribute('aria-valuemax')).toBe('1000')
  expect(bars[3].getAttribute('aria-valuenow')).toBe('10')
  expect(bars[3].getAttribute('aria-valuetext')).toContain('110%')
  expect(node.innerHTML).not.toMatch(/NaN|Infinity/)
})

test('summary indicates direction separately from metric favorability and shows inclusive period subtitles', () => {
  const analysis = { ...result.analysis, comparison: { ...comparison, favorability: -1 } }
  const node = render(<Summary result={{ ...result, analysis }} />)
  expect(node.querySelector('[data-tone="negative"]').textContent).toContain('+20元')
  expect(node.querySelector('.lucide-trending-up')).toBeTruthy()
  expect(node.textContent).toContain('2026-01-01 至 2026-01-07')
  expect(node.textContent).toContain('2025-12-25 至 2025-12-31')
})

test('sealed evidence mounts in the drawer, and verification is scoped to the current record', async () => {
  const request = vi.fn(async () => Response.json({ id: result.id, verified: true, edition: 'test' }))
  vi.stubGlobal('fetch', request)
  await mount(<MemoryRouter><ResultView result={result} builder /></MemoryRouter>)
  const dialog = host.querySelector('dialog')
  dialog.showModal = () => { dialog.open = true }
  dialog.close = () => { dialog.open = false }
  expect(host.innerHTML).not.toMatch(/receipt-data|record-digest|method-digest|claim-id/)
  await click('查看原件与审计证据')
  expect(dialog.open).toBe(true)
  for (const text of ['receipt-data', 'record-digest', 'method-digest', 'claim-id']) expect(dialog.textContent).toContain(text)
  await click('关闭')
  expect(dialog.open).toBe(false)
  await click('一键离线核验')
  expect(request.mock.calls[0][0]).toBe('/api/tally/records/analysis-id/verify')
  expect(host.textContent).toContain('原件回放核验通过')
  request.mockResolvedValueOnce(Response.json({ id: 'different', verified: true }))
  await click('一键离线核验')
  expect(host.textContent).not.toContain('原件回放核验通过')
  expect(host.textContent).toContain('未能确认')
})

test('tools respect permissions, open one at a time, and retain follow-up drafts', async () => {
  await mount(<MemoryRouter><ResultView result={result} builder /></MemoryRouter>)
  const actions = host.querySelector('.tg-action-bar')
  for (const text of ['沿用原观测', '单点调查', '出具报告', '创建监控', '保存工作流', '更正或撤回'])
    expect(actions.textContent).toContain(text)
  expect(host.querySelector('.tg-action-tool form')).toBeNull()
  await click('沿用原观测')
  await act(async () => host.querySelector('input[name=group]').click())
  await click('保存工作流')
  expect(host.querySelectorAll('.tg-action-tool details[open]')).toHaveLength(1)
  expect(host.querySelector('.tg-action-tool:not([hidden])').textContent).toContain('工作流名称')
  await click('沿用原观测')
  expect(host.querySelector('input[name=group]').checked).toBe(true)
  const reader = render(<MemoryRouter><ResultView result={{ ...result, owned: false }} /></MemoryRouter>)
  expect(reader.querySelector('.tg-next-steps')).toBeNull()
})

test('the graph plots displayed nets only and deduplicates all visible claim limits', () => {
  const limit = '仅用于已核对分组'
  const value = { displayed_rows: [{ members: ['华南'], net: '1/2' }], full_partitions: [{ members: ['private_group'] }],
    parent_total: '120', hidden_net: { contribution: '-1/2', operands: { secret: 42 } },
    assurance: { achieved_level: 'L2', claim_limits: [limit] },
    analysis: { ...result.analysis, claims: [{ limit: '  ' + limit + ' ' }], checks: [{ state: 'unknown', limit }] } }
  const node = render(<GraphResult value={value} release={release} />)
  expect(node.querySelector('figure').textContent).toContain('华南+0.5元')
  expect(node.innerHTML).not.toMatch(/private_group|secret|<p><\/p>/)
  expect(node.textContent.split(limit)).toHaveLength(2)
  expect(node.querySelector('aside').closest('details')).toBeNull()
})

test('date shortcuts and mode changes invalidate an existing preview before execution', async () => {
  const request = vi.fn(async url => Response.json(url.includes('catalog') ? { releases: [] } :
    { assurance: { target_level: 'L2' }, rendered_definition: '已核对条件', rendered_population: '全部门店' }))
  vi.stubGlobal('fetch', request)
  await mount(<TemporalQuery release={release} initial={period} />)
  await click('查看查询计划')
  expect(host.textContent).toContain('确认并查询')
  await click('近 14 天')
  expect(host.querySelector('input[type=date]').value).toBe('2025-12-25')
  expect(host.textContent).toContain('查看查询计划')
  await click('查看查询计划')
  expect(request.mock.calls[1][0]).toBe('/api/tally/v2/plan')
  expect(JSON.parse(request.mock.calls[1][1].body).period.start).toBe('2025-12-25')
  await click('双时间重述')
  expect(host.querySelectorAll('input[type=datetime-local]')).toHaveLength(2)
  await click('按知识时点查询')
  expect(host.textContent).toContain('查看查询计划')
  expect(host.textContent).not.toContain('确认并查询')
})

test('legacy ResultView shows claim limits outside details and masks restricted audit fields', async () => {
  const limit = '仅解释本视角的会计贡献，不能推定业务原因。'
  const marked = {
    ...result,
    observations: {
      ...result.observations,
      target: {
        ...result.observations.target,
        sources: { private_source: 'LEAK_SRC' },
        receipts: [{ query_id: 'q1', row_count: 2, private_note: 'LEAK_NOTE', source_pins: { s: 'LEAK_PIN' } }],
      },
    },
    analysis: {
      ...result.analysis,
      claims: [{ id: 'c1', kind: 'C06', limit, payload: { secret: 'LEAK_PAYLOAD' } }],
      views: { C06: { method: 'ratio.midpoint/1', unit: '个百分点', groups: ['line'], components: ['a', 'b'],
        center: '1/2', totals: { rate: '2', mix: '-12' }, rows: [], full_partitions: [{ members: ['LEAK_PART'] }] } },
    },
  }
  await mount(<MemoryRouter><ResultView result={marked} builder onDone={vi.fn()} onRefresh={vi.fn()} /></MemoryRouter>)
  const outsideDetails = host.innerHTML.replace(/<details\b[^>]*>[\s\S]*?<\/details>/g, '')
  expect(outsideDetails).toContain(limit)
  const drawer = host.querySelector('dialog.tg-drawer')
  drawer.showModal = () => { drawer.open = true }
  drawer.close = () => { drawer.open = false }
  await click('查看原件与审计证据')
  expect(drawer.open).toBe(true)
  expect(drawer.innerHTML).not.toMatch(/LEAK_SRC|LEAK_NOTE|LEAK_PIN|LEAK_PAYLOAD|LEAK_PART/)
})
