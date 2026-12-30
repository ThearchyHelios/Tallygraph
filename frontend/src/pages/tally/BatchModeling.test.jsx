// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { BatchModeling } from './BatchModeling'
import { Modeling } from './Modeling'

const base = '/v2/batch-modeling'
const batches = base + '/batches'
const detail = batches + '/plan'
const itemPath = detail + '/items/revenue'
const zone = 'Asia/Shanghai'
const directory = {
  sources: [
    { id: 'erp', name: 'ERP 业务库', kind: 'postgres', table_count: 42,
      tables: [{ table: 'orders', label: '订单' }, { table: 'sales', label: '销售' }] },
    { id: 'mes', name: 'MES 工厂库', kind: 'mysql', table_count: 73,
      tables: [{ table: 'orders', label: '生产订单' }, { table: 'output', label: '合格入库' }] },
  ],
  total_sources: 2, total_tables: 115, published_metrics_count: 4,
}
const released = { graph_format: 'tallygraph/2', calendar: { zone }, version: 3, active: true, paused: false,
  name: '已批准的收入', release_id: 'rel_valid' }
const catalog = { builder: true, admin: true, releases: [released,
  { ...released, release_id: 'stopped', paused: true }, { ...released, release_id: 'historical', active: false },
  { ...released, release_id: 'wrong_zone', calendar: { zone: 'UTC' } }, { ...released, release_id: 'legacy', graph_format: 'tallygraph/1' }] }
const providers = ['a', 'b'].map(id => ({ id, name: '模型 ' + id, model: 'model', host: id + '.test', destination: 'dest-' + id }))
const candidate = { source_id: 'erp', source_name: 'ERP 业务库', table: 'orders', label: '销售订单',
  score: 42.5, reasons: ['命中订单金额', '命中 private_note'], matched_columns: ['day', 'amount', 'private_cost', 'fact.payload'],
  private_note: 'LEAK_NOTE', payload: 'LEAK_DATA' }
const revenue = { id: 'revenue', metric_key: 'erp_revenue', kind: 'leaf', name: '净销售额', unit: '元', layer: 0,
  depends_on: [], external_release_ids: [], status: 'ready', can_launch: true, recommended_sources: [candidate],
  selected_sources: [{ source_id: 'erp', table: 'orders' }], diagnostics: { source_pins: ['LEAK_PINS'] } }
const output = { ...revenue, id: 'output', metric_key: 'mes_output', name: '合格产量', unit: '件',
  selected_sources: [{ source_id: 'mes', table: 'output' }], recommended_sources: [] }
const composite = { ...revenue, id: 'margin', metric_key: 'gross_profit', name: '产品毛利', kind: 'composite', layer: 1,
  depends_on: ['erp_revenue'], external_release_ids: ['rel_cost'], status: 'planned', can_launch: false,
  selected_sources: [], recommended_sources: [], blocked_reason: '等待净销售额发布' }
const plan = { id: 'plan', name: '经营指标体系', zone, revision: 1, items: [composite, revenue, output],
  summary: { total: 3, leaf: 2, composite: 1, layers: 2, distinct_databases: 2, ready_to_launch: 2, in_progress: 0,
    needs_action: 0, published: 0, failed: 0 },
  conformed_dimensions: [{ key: 'region', label: '大区' }, { key: 'product', label: '产品', conflict: { type: 'unit', private_reason: 'LEAK' } }],
  warnings: [
    { code: 'dimension_conflict', message: '产品单位不一致' },
    { code: 'cross_db_multi_fact', metric_key: 'erp_revenue', message: '请分库汇总事实表' },
    { code: 'fan_in_exceeds_32', message: '请拆成中间层' },
    { code: 'no_candidate_tables', message: '需要手动选表' },
  ], inbox: {},
}
const draft = { id: 'd_1', name: '毛利审核稿', fingerprint: 'f1', reviews: {}, author: 'owner', created_at: '2026-12-20',
  definition: { model: {}, binding: {} }, impact: { risk: 'new', changed: [], preserved_records: 0, pinned_watches: [] } }
const study = { id: 'st_1', revision: 1, zone, progress: { status: 'interview' } }

let container, root, requests, responses, review
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  review = vi.fn()
  requests = []
  responses = {
    '/catalog': catalog, '/catalog?history=true': catalog, '/learning': { providers }, '/learning/st_1': study,
    '/sources': { sources: [] }, '/drafts': { drafts: [draft] }, '/drafts/d_1': draft,
    [base + '/catalog']: directory, [batches]: { batches: [plan] }, [detail]: plan,
    ['POST ' + batches]: plan,
  }
  vi.stubGlobal('fetch', vi.fn(async (url, init) => {
    const path = url.slice('/api/tally'.length)
    const method = init.method || 'GET'
    requests.push({ method, path, body: init.body && JSON.parse(init.body) })
    const body = responses[method === 'GET' ? path : method + ' ' + path]
    if (body instanceof Response) return body
    return body ? Response.json(body) : Response.json({ detail: 'unexpected request' }, { status: 400 })
  }))
})
afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.unstubAllGlobals()
})

const mount = (element = <BatchModeling catalog={catalog} review={review} />) => act(async () => {
  root.render(<MemoryRouter initialEntries={['/tally/models']}>{element}</MemoryRouter>)
})
const node = (selector, scope = container) => scope.querySelector(selector)
const all = (selector, scope = container) => [...scope.querySelectorAll(selector)]
const named = (name, scope) => node('[name="' + name + '"]', scope)
const button = (text, scope) => all('button', scope).find(b => b.textContent.trim() === text)
const press = el => act(async () => el.click())
const click = (text, scope) => press(button(text, scope))
const change = (field, value) => act(async () => {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), 'value').set.call(field, value)
  field.dispatchEvent(new Event(field.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }))
})
const mutations = () => requests.filter(r => r.method !== 'GET')
const active = async () => { await mount(); await change(named('batch'), 'plan') }
const article = (metric = revenue) => node('article[aria-label="' + metric.name + '"]')
const provider = id => node('.tg-gov-models input[value="' + id + '"]')
const consent = () => node('.tg-gov-models input[type=checkbox]')
const authorize = async () => { await press(provider('a')); await press(consent()) }
const grant = { provider: 'a', destination: 'dest-a', approved: true }
const assertMasked = () => expect(container.innerHTML).not.toMatch(/private_|source_pins|payload|full_partitions|LEAK/i)

test('the sample plans three leaves and two composites against all authorized databases with zero model calls', async () => {
  await mount()
  expect(container.textContent).toContain('已接入 2 个数据库 · 共 115 张表 · 已发布 4 个指标')
  expect(all('.tg-batch-db').map(b => b.textContent)).toEqual(['ERP 业务库 postgres 42 张表', 'MES 工厂库 mysql 73 张表'])
  expect(button('全部已授权只读库').getAttribute('aria-pressed')).toBe('true')
  expect(all('[aria-label="批量跨库建模流程"] li')).toHaveLength(4)
  expect(named('raw_spec').maxLength).toBe(200000)
  expect(button('生成批量计划').disabled).toBe(true)
  await click('加载跨库示例')
  const raw = named('raw_spec').value
  const sample = JSON.parse(raw)
  expect(sample.map(row => row.kind)).toEqual(['leaf', 'leaf', 'leaf', 'composite', 'composite'])
  for (const row of sample.slice(3)) expect(sample.map(m => m.metric_key)).toEqual(expect.arrayContaining(row.depends_on))
  expect(node('.tg-gov-models')).toBeNull()
  await click('生成批量计划')
  expect(mutations()).toEqual([{ method: 'POST', path: batches, body: { name: 'ERP、MES 与财务跨库经营指标',
    zone: Intl.DateTimeFormat().resolvedOptions().timeZone, raw_spec: raw, items: null, source_ids: [], top_k: 6,
    use_model: false, consent: null } }])
  expect(named('batch').value).toBe('plan')
  expect(article()).toBeTruthy()
  await click('新建批量计划')
  expect(named('raw_spec').value).toBe('')
})

test('CSV paste supports more than 12 databases and validates the separate candidate count', async () => {
  const sources = Array.from({ length: 14 }, (_, i) => ({ ...directory.sources[0], id: 'db_' + i, name: '库 ' + i }))
  responses[base + '/catalog'] = { ...directory, sources, total_sources: 14 }
  await mount()
  for (const chip of all('.tg-batch-db').slice(0, 13)) await press(chip)
  await change(named('name'), '门店计划')
  await change(named('zone'), zone)
  const csv = 'name,materials\n门店收入,每日完成的销售订单'
  await change(named('raw_spec'), csv)
  for (const k of ['0', '13', '1.5']) {
    await change(named('top_k'), k)
    expect(button('生成批量计划').disabled).toBe(true)
  }
  await change(named('top_k'), '12')
  await click('生成批量计划')
  expect(mutations()[0].body).toMatchObject({ raw_spec: csv, name: '门店计划', zone, top_k: 12,
    source_ids: sources.slice(0, 13).map(s => s.id), consent: null, use_model: false })
})

test('AI decomposition needs fresh provider consent and does not transfer approval to learning', async () => {
  await mount()
  await click('加载跨库示例')
  await press(all('input[name=decomposition]')[1])
  await press(provider('b'))
  await click('生成批量计划')
  expect(mutations()).toHaveLength(0)
  await press(consent())
  await press(provider('a'))
  expect(consent().checked).toBe(false)
  await press(consent())
  await change(named('raw_spec'), '1. 统计工单每日合格件数')
  expect(button('生成批量计划').disabled).toBe(true)
  await press(consent())
  await click('生成批量计划')
  expect(mutations()[0].body).toMatchObject({ use_model: true, consent: grant })
  expect(consent()).toBeNull()
  expect(button('一键启动当前可执行层（Layer 0 · 2 项）').disabled).toBe(true)
})

test('file import preserves the previous input when a file exceeds the limit', async () => {
  await mount()
  const input = node('input[type=file]')
  expect(input.accept).toBe('.csv,.md,.txt')
  const importFile = content => act(async () => {
    Object.defineProperty(input, 'files', { configurable: true, value: [{ name: 'metrics.md', text: async () => content }] })
    input.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await importFile('# 销售额\n按日统计')
  expect(named('raw_spec').value).toBe('# 销售额\n按日统计')
  await importFile('x'.repeat(200001))
  expect(node('[role=alert]').textContent).toContain('200,000')
  expect(named('raw_spec').value).toBe('# 销售额\n按日统计')
})

test('the DAG is layer ordered, highlights conflicts and keeps warnings visible and KPIs stable through local filters', async () => {
  const trial = { ...output, status: 'needs_trial', can_launch: false }
  responses[detail] = { ...plan, items: [composite, revenue, trial], summary: { ...plan.summary, needs_action: 1 } }
  await active()
  const names = () => all('article.tg-batch-item h3').map(h => h.textContent)
  const kpis = () => all('[aria-label="批量建模概览"] .tg-kpi-value').map(el => el.textContent)
  expect(kpis()).toEqual(['3', '2', '2 / 1', '1 / 0'])
  expect(names()).toEqual(['净销售额', '合格产量', '产品毛利'])
  expect(node('[aria-label="一致性维度"]').textContent).toContain('大区')
  expect(node('[aria-label="一致性维度"] [data-tone=caution]').textContent).toContain('产品')
  const warning = node('[role=alert][aria-label="计划提醒"]')
  expect(warning.closest('details')).toBeNull()
  for (const w of plan.warnings) expect(warning.textContent).toContain(w.message)
  expect(article(composite).textContent).toContain('外部发布 · rel_cost')
  expect(article(composite).textContent).toContain('待发布')
  expect(node('[name=source_id]', article(composite))).toBeNull()
  expect(article().textContent).toContain('42.5 分')
  expect(article().textContent).toContain('命中订单金额')
  expect(article().textContent).toContain('day、amount')
  assertMasked()
  const initial = requests.length
  for (const [filter, expected] of [
    ['Layer 0 原子', ['净销售额', '合格产量']], ['Layer 1+ 复合', ['产品毛利']], ['可启动', ['净销售额']],
    ['待处理', ['合格产量']], ['已发布', []], ['失败', []],
  ]) {
    await click(filter)
    expect(names()).toEqual(expected)
    expect(kpis()).toEqual(['3', '2', '2 / 1', '1 / 0'])
  }
  await click('清除筛选')
  const search = node('[aria-label="搜索指标名称、键名或数据库"]')
  for (const [query, expected] of [[' 销售 ', '净销售额'], ['Gross_PROFIT', '产品毛利'], ['工厂库', '合格产量']]) {
    await change(search, query)
    expect(names()).toEqual([expected])
  }
  expect(requests).toHaveLength(initial)
  expect(kpis()).toEqual(['3', '2', '2 / 1', '1 / 0'])
})

test('leaf edits survive filters, enforce 12 distinct source/table pairs and PATCH only the public selection', async () => {
  const selected_sources = [...revenue.selected_sources,
    ...Array.from({ length: 11 }, (_, i) => ({ source_id: 'erp', table: 't_' + i }))]
  const revenueFull = { ...revenue, selected_sources, recommended_sources: [candidate, { ...candidate, table: 'sales' }] }
  responses[detail] = { ...plan, items: [revenueFull, output, composite] }
  const expected = [...selected_sources.slice(0, 11), { source_id: 'mes', table: 'orders' }]
  responses['PATCH ' + itemPath] = { ...plan, items: [{ ...revenueFull, selected_sources: expected }, output, composite] }
  await active()
  const tables = () => all('input[name=selected_sources]', article())
  expect(article().textContent).toContain('已选 12 / 12 张表')
  expect(article().textContent).toContain('请先取消一张')
  expect(tables()[1].disabled).toBe(true)
  expect(article(output).textContent).toContain('已选 1 / 12 张表')
  await change(named('source_id', article()), 'mes')
  await change(named('table', article()), 'orders')
  expect(button('添加表', article()).disabled).toBe(true)
  await press(tables().at(-1))
  expect(tables()[1].disabled).toBe(false)
  await click('添加表', article())
  expect(article().textContent).toContain('已选 12 / 12 张表')
  expect(tables()[1].disabled).toBe(true)
  await click('Layer 1+ 复合')
  await click('全部')
  expect(tables().at(-1).getAttribute('aria-label')).toBe('MES 工厂库 · orders')
  await authorize()
  expect(button('一键启动当前可执行层（Layer 0 · 2 项）').disabled).toBe(true)
  await click('保存选表', article())
  expect(mutations()).toEqual([{ path: itemPath, method: 'PATCH', body: { selected_sources: expected } }])
  expect(article().textContent).not.toContain('选表未保存')
  expect(consent().checked).toBe(false)
  responses['PATCH ' + itemPath] = plan
  await click('重新召回推荐表', article())
  expect(mutations().at(-1)).toEqual({ path: itemPath, method: 'PATCH', body: { re_retrieve: true } })
  expect(article().textContent).toContain('已选 1 / 12 张表')
  assertMasked()
})

test('only active unpaused same-zone v2 releases can satisfy a leaf and unlock downstream learning', async () => {
  const bound = { ...revenue, status: 'published', can_launch: false, release_id: released.release_id }
  const ready = { ...composite, can_launch: true, status: 'ready', blocked_reason: null }
  responses['POST ' + itemPath + '/link-release'] = { ...plan, items: [bound, ready], summary: { ...plan.summary, published: 1 } }
  await active()
  const select = named('release_id', article())
  expect(all('option', select).map(o => o.value)).toEqual(['', released.release_id])
  expect(button('绑定已有发布', article()).disabled).toBe(true)
  await change(select, released.release_id)
  await click('绑定已有发布', article())
  expect(mutations()).toEqual([{ path: itemPath + '/link-release', method: 'POST', body: { release_id: 'rel_valid' } }])
  expect(node('[aria-label="上游依赖"] [data-tone=good]').textContent).toContain('erp_revenue · 已发布')
  expect(named('item_ids', article(composite))).toBeTruthy()
  expect(button('一键启动当前可执行层（Layer 1 · 1 项）')).toBeTruthy()
  expect(button('保存选表', article())).toBeUndefined()
  await click('已发布')
  expect(all('article')).toEqual([article()])
})

test('a wave requires consent, isolates launch failures, and allows only the chosen item on retry', async () => {
  const failed = { ...output, status: 'failed', last_error: '模型响应超时' }
  const after = { ...plan, items: [{ ...revenue, can_launch: false, status: 'studying', study_id: 'st_1' }, failed, composite] }
  responses['POST ' + detail + '/launch'] = { batch: after, results: [
    { item_id: 'revenue', metric_key: 'erp_revenue', outcome: 'launched', study_id: 'st_1' },
    { item_id: 'output', metric_key: 'mes_output', outcome: 'failed', error: '模型响应超时' },
  ] }
  await active()
  const wave = '一键启动当前可执行层（Layer 0 · 2 项）'
  await click(wave)
  expect(mutations()).toHaveLength(0)
  await authorize()
  await press(named('share_values'))
  await press(provider('b'))
  expect(button(wave).disabled).toBe(true)
  await authorize()
  expect(named('share_values').checked).toBe(false)
  await press(named('share_trial'))
  await click(wave)
  expect(mutations()).toEqual([{ path: detail + '/launch', method: 'POST',
    body: { layer: 0, consent: grant, share_trial: true, share_values: false, observed_only: false } }])
  const results = all('[aria-label="逐项启动结果"] li')
  expect(results[0].textContent).toMatch(/erp_revenue.*已启动.*st_1/)
  expect(results[1].textContent).toMatch(/mes_output.*失败.*模型响应超时/)
  expect(node('a', article()).getAttribute('href')).toBe('/tally/models?study=st_1')
  expect(article(output).textContent).toContain('可勾选此项重试')
  expect(consent().checked).toBe(false)
  await click('失败')
  await press(named('item_ids', article(output)))
  await press(named('observed_only'))
  await press(consent())
  await click('启动已勾选指标 (1)')
  expect(mutations().at(-1).body).toEqual({ item_ids: ['output'], consent: grant, share_trial: false, share_values: false, observed_only: true })
})

function reviewQueue() {
  const entry = { item_id: 'revenue', metric_key: 'erp_revenue', name: '净销售额', layer: 0, study_id: 'st_1',
    summary: '请确认口径', action_href: '/tally/models?study=private_hidden', source_pins: 'LEAK_PINS', payload: 'LEAK_DATA' }
  return {
    needs_clarification: [{ ...entry, status: 'needs_clarification' }],
    needs_registration: [{ ...entry, status: 'needs_registration', study_id: 'st_2', summary: '审核包已就绪' }],
    needs_trial: [{ ...entry, status: 'needs_trial', study_id: 'st_3', summary: '请试算 fact.private_rate' }],
    ready_to_submit: [{ ...entry, status: 'ready_to_submit', study_id: 'st_4', summary: '提交双步审批' }],
    draft_pending_review: [{ ...entry, item_id: 'draft', status: 'draft_pending_review', draft_id: draft.id, summary: '等待双签' }],
    ready_to_launch_next_wave: [{ ...entry, item_id: 'output', metric_key: 'mes_output', name: '合格产量',
      status: 'ready', study_id: null, summary: '已解锁' }],
    failed: [{ ...entry, study_id: null, status: 'failed', summary: '异常 full_partitions[0].payload' }],
  }
}

test('inbox groups all seven queues, masks restricted paths, and routes real study, draft and launch actions', async () => {
  responses[detail] = { ...plan, inbox: reviewQueue() }
  await active()
  await click('集中审签收件箱')
  const labels = ['待澄清问题', '待审核包登记', '待实库试算', '待送审发布', '已解锁下一层', '启动失败需重试']
  const sections = all('.tg-batch-group')
  expect(sections.map(s => s.getAttribute('aria-label'))).toEqual(labels)
  expect(sections.map(s => node('.tg-status-pill', s).textContent)).toEqual(['1 项', '1 项', '1 项', '2 项', '1 项', '1 项'])
  expect(all('.tg-batch-group a').map(a => a.textContent)).toEqual(['前往澄清', '去登记审核包', '去试算', '打开学习任务'])
  expect(all('.tg-batch-group a').map(a => a.getAttribute('href'))).toEqual([1, 2, 3, 4].map(i => '/tally/models?study=st_' + i))
  expect(sections[0].textContent).toMatch(/净销售额.*Layer 0.*请确认口径/)
  assertMasked()
  await click('审核草案')
  expect(review).toHaveBeenCalledWith(draft.id)
  await click('前往启动')
  expect(document.activeElement).toBe(node('.tg-batch-launch'))
  expect(button('启动已勾选指标 (1)')).toBeTruthy()
  expect(mutations()).toHaveLength(0)
})

test('Modeling restores the same batch after opening a study, including repeat navigation, and opens a specific draft', async () => {
  responses[detail] = { ...plan, inbox: reviewQueue() }
  await mount(<Modeling catalog={catalog} refresh={0} reload={vi.fn()} />)
  const tabs = node('[aria-label="建模方式"]')
  const selected = () => node('button[aria-pressed=true]', tabs).textContent
  expect(all('button', tabs).slice(0, 3).map(b => b.textContent)).toEqual(['AI 业务学习', '批量跨库建模', '从表建模'])
  await click('批量跨库建模', tabs)
  await change(named('batch'), 'plan')
  for (let index = 0; index < 2; index++) {
    await click('集中审签收件箱')
    await press(node('.tg-batch-group a'))
    expect(selected()).toBe('AI 业务学习')
    expect(node('[aria-label="继续建模"]').value).toBe('st_1')
    await click('批量跨库建模', tabs)
    expect(named('batch').value).toBe('plan')
  }
  await click('集中审签收件箱')
  await click('审核草案', node('.tg-batch-group[aria-label="待送审发布"]'))
  expect(selected()).toContain('审核草案')
  expect(named('draft').value).toBe(draft.id)
  expect(container.textContent).toContain('毛利审核稿')
  expect(node('[aria-label="双步签审与发布"]')).toBeTruthy()
})

test('manual refresh syncs studies while a rejected edit stays recoverable and diagnostic errors stay screened', async () => {
  await active()
  responses['PATCH ' + itemPath] = Response.json({ detail: '请核对库中的 source_pins 和 private_table' }, { status: 409 })
  await press(named('selected_sources', article()))
  await click('保存选表', article())
  expect(node('[role=alert]', article()).textContent).toContain('已隐藏受限信息')
  expect(article().textContent).toContain('选表未保存')
  await click('撤销选表更改')
  responses[detail] = { ...plan, items: [{ ...revenue, status: 'needs_trial', can_launch: false, study_id: 'st_1',
    last_error: '检查 records[1].full_partitions' }, output, composite] }
  await click('刷新进度')
  expect(requests.filter(r => r.path === detail)).toHaveLength(2)
  expect(article().textContent).toContain('待试算')
  expect(named('item_ids', article())).toBeNull()
  expect(node('a', article()).textContent).toBe('打开学习任务')
  expect(button('保存选表', article())).toBeUndefined()
  assertMasked()
})

test('a large unfiltered wave requests the contract maximum and leaves the remainder for a fresh launch', async () => {
  const items = Array.from({ length: 21 }, (_, i) => ({ ...composite, id: 'm' + i, name: '指标 ' + i,
    metric_key: 'metric_' + i, layer: 1, status: 'ready', can_launch: true, depends_on: [], blocked_reason: null }))
  responses[detail] = { ...plan, items, summary: { ...plan.summary, total: 21, ready_to_launch: 21, composite: 21, leaf: 0 } }
  responses['POST ' + detail + '/launch'] = { batch: { ...plan, items: items.slice(20) }, results: [] }
  await active()
  await change(node('input[type=search]'), 'metric_20')
  expect(all('article')).toHaveLength(1)
  await authorize()
  await click('一键启动当前可执行层（Layer 1 · 20 项）')
  expect(mutations()[0].body).toEqual({ layer: 1, consent: grant, observed_only: false, share_trial: false, share_values: false, max_items: 20 })
  expect(button('一键启动当前可执行层（Layer 1 · 1 项）').disabled).toBe(true)
})

test('refresh never carries approval or optional sharing to a changed plan, and removes an unavailable plan', async () => {
  await active()
  await authorize()
  await press(named('share_values'))
  responses[detail] = { ...plan, items: [revenue] }
  await click('刷新进度')
  expect(consent().checked).toBe(false)
  await press(consent())
  expect(named('share_values').checked).toBe(false)
  responses[detail] = Response.json({ detail: '该计划不可用' }, { status: 404 })
  await click('刷新进度')
  expect(node('[role=alert]').textContent).toContain('该计划不可用')
  expect(article()).toBeNull()
  expect(node('.tg-batch-launch')).toBeNull()
})

test('paused published study disables editing and launch forwards plan_digest when present', async () => {
  const paused = { ...revenue, status: 'planned', can_edit: false, can_launch: false, study_id: 'st_paused',
    blocked_reason: '已发布版本当前已暂停或不可用，请在「发布版本」恢复启用或重新修订。' }
  responses[detail] = { ...plan, plan_digest: 'digest_v2', items: [paused, output, composite] }
  responses['POST ' + detail + '/launch'] = { batch: responses[detail], results: [] }
  await active()
  const card = article()
  expect(all('input[name=selected_sources]', card).every(box => box.disabled)).toBe(true)
  expect(button('保存选表', card)).toBeUndefined()
  expect(card.textContent).toContain('已暂停或不可用')
  await authorize()
  await click('一键启动当前可执行层（Layer 0 · 1 项）')
  expect(mutations().at(-1).body.expected_plan_digest).toBe('digest_v2')
})
