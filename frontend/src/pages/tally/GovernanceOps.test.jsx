// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { Modeling } from './Modeling'
import { LearnRegistration, Review } from './LearnRegistration'
import { BeginRecovery, Progress } from './LearnProgress'
import { LearnTrial } from './LearnTrial'
import { TableBuilder, FromAsset } from './Sources'
import { PlatformCutover } from './PlatformCutover'

const catalog = { builder: true, admin: true, releases: [] }
const period = { start: '2026-02-01', end: '2026-02-05' }
const source = { id: 'local', name: '门店', tables: { orders: [
  { name: 'day', type: 'date' }, { name: 'sales', type: 'number' }, { name: 'visits', type: 'number' },
] } }
const draft = {
  id: 'pending', name: '净收入', fingerprint: 'revision-hash', author: 'Owner', created_at: period.start,
  reviews: { model: { actor: 'Reviewer', at: period.start, reason: '已核对口径' } },
  definition: { model: {}, binding: {} },
  impact: { risk: 'binding', changed: ['binding.calendar'], preserved_records: 7, pinned_watches: ['watch'] },
}
const released = {
  name: '日均收入', release_id: 'daily', version: 2, active: true, paused: false, binding_key: 'Sales_North',
  space_id: 'space', model_revision: 'model', binding_revision: 'binding', manifest: 'manifest', disabled: [],
}
const registration = {
  version: 'v1', issue_id: 'question', status: 'open', actions: ['register'],
  options: [{ id: 'one', index: 0, label: '期末收入', execution: { fact: { table: 'sales', day: 'day', keys: ['id'] } }, items: [] }],
}
const study = {
  id: 'task', revision: 4, zone: 'UTC', tables: { sales: { source_id: 'source' } },
  progress: { status: 'registration', registration },
}
const packet = {
  study_id: study.id, head_revision: 4, selected_variant_index: 0, packet_id: 'packet', period, as_of: '2026-02-08T00:00:00Z',
  actor_id: 'actor', authority_digest: 'grant', evidence_digest: 'record', option_digest: 'one',
  rendered_definition: '按期末部门计算实收', rendered_population: '全部门店', achieved_assurance: 'L3',
  recommended_roster: { mode: 'L3_roster_snapshot', source_id: 'other', table: 'roster', snapshot_id: 'fixed',
    row_count: 17, content_digest: 'input', allow_empty_days: true },
  contrasts: [{ contrast_id: '1', summary: '角色 current · 期末', variant_values: { 当日: '25', 期末: '17' },
    affected_row_count: 8, sample_witnesses: [{ day: period.start, key: ['store-3'], selected: { amount: 0 }, alternative: { amount: 8 } }] }],
  exceptions: [{ item_id: 'late', summary: '延迟入账', source_span: '跨日补录', kind: 'conflict', default_suggestion: 'apply' }],
}

let root, container, responses, fetchMock
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  responses = {
    '/catalog': catalog,
    '/catalog?history=true': { releases: [released,
      { ...released, name: '退款', binding_key: 'Returns', paused: true, release_id: 'refund' },
      { ...released, active: false, paused: true, release_id: 'old', version: 1 }] },
    '/drafts': { drafts: [draft, { ...draft, id: 'done', reviews: { published: {} } }] },
    '/drafts/pending': draft, '/drafts/pending/review': {},
    '/sources': { sources: [source], metrics: [], workflows: [] },
    '/learning': { providers: ['first', 'second'].map(id => ({ id, model: 'model', name: id, host: id + '.test', destination: id })) },
    '/learning/task': study,
  }
  fetchMock = vi.fn(async url => {
    const path = url.slice('/api/tally'.length)
    return Object.hasOwn(responses, path) ? Response.json(responses[path]) : Response.json({ detail: 'unexpected request' }, { status: 400 })
  })
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.unstubAllGlobals()
})

const mount = element => act(async () => root.render(element))
const modeling = (url = '/tally/models') => mount(<MemoryRouter initialEntries={[url]}>
  <Modeling catalog={catalog} refresh={0} reload={vi.fn()} />
</MemoryRouter>)
const node = (selector, scope = container) => scope.querySelector(selector)
const all = (selector, scope = container) => [...scope.querySelectorAll(selector)]
const button = (label, scope) => all('button', scope).find(b => b.textContent.trim() === label)
const click = (label, scope) => act(async () => button(label, scope).click())
const change = (field, value) => act(async () => {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), 'value').set.call(field, value)
  field.dispatchEvent(new Event(field.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }))
})
const current = label => node(`[aria-label="${label}"] [aria-current="step"] .tg-step-label`).textContent

test('the journey tracks all modeling tabs, open drafts and the two independent approval gates', async () => {
  await modeling()
  const journey = () => current('建模与发布流程')
  expect(current('AI 学习流程')).toBe('选源启动')
  expect(node('[aria-label="建模与发布流程"]').textContent).toContain('1 份草案待审核')
  for (const tab of ['从表建模', '原生资产', 'AI 业务学习']) {
    await click(tab)
    expect(journey()).toBe('选择来源与建模')
  }
  await click('定义编辑')
  expect(journey()).toBe('核对定义与影响')
  await click('审核草案 · 1')
  expect(journey()).toBe('双步签审')
  const steps = all('[aria-label="双步签审与发布"] li').map(li => li.textContent)
  expect(steps).toEqual([expect.stringContaining('业务定义审批已确认'), '本地绑定审批待确认', '发布并启用等待双步审批'])
  expect(node('[aria-label="发布影响"] .tg-status-pill').dataset.tone).toBe('danger')
  expect(button('发布并启用')).toBeUndefined()
  expect(button('确认本地绑定').disabled).toBe(true)
  await change(node('[name="review"]'), '核对日期')
  await click('确认本地绑定')
  expect(JSON.parse(fetchMock.mock.lastCall[1].body)).toEqual({ step: 'binding', reason: '核对日期', fingerprint: draft.fingerprint })
  await click('发布版本')
  expect(journey()).toBe('已发布版本管理')
})

test('release search combines status, metric and case-insensitive binding without fetching again', async () => {
  await modeling()
  await click('发布版本')
  const requests = fetchMock.mock.calls.length
  const names = () => all('article h3').map(h => h.textContent)
  await click('已暂停')
  expect(names()).toEqual(['退款 · v2'])
  await change(node('input[type=search]'), ' sales_NORTH ')
  expect(names()).toEqual([])
  await click('清除筛选')
  await change(node('input[type=search]'), '日均')
  expect(names()).toEqual(['日均收入 · v2', '日均收入 · v1'])
  await click('历史')
  expect(names()).toEqual(['日均收入 · v1'])
  await click('已生效')
  expect(names()).toEqual(['日均收入 · v2'])
  expect(fetchMock).toHaveBeenCalledTimes(requests)
})

test('restoring a registration synchronizes both journeys and switching providers clears consent', async () => {
  await modeling('/tally/models?study=task')
  expect(current('建模与发布流程')).toBe('核对定义与影响')
  expect(current('AI 学习流程')).toBe('审核包登记')
  const models = node('.tg-gov-models')
  const [first, second] = all('input[type=radio]', models)
  await act(async () => first.click())
  await act(async () => node('input[type=checkbox]', models).click())
  expect(container.textContent).toContain('另行授权')
  await act(async () => second.click())
  expect(models.textContent).toContain('交给 second.test')
  expect(node('input[type=checkbox]', models).checked).toBe(false)
  expect(container.textContent).not.toContain('另行授权')
})

test('packet witnesses preserve zero and changing an exception invalidates semantic and authority attestations', async () => {
  const submit = vi.fn()
  await mount(<Review item={study} packet={packet} submit={submit} />)
  for (const text of ['知识时点', '角色 current', '8 条受影响', '跨日补录', '延迟入账', '独立清单核对'])
    expect(container.textContent).toContain(text)
  expect(all('tbody td').map(cell => cell.textContent)).toEqual(['store-3', '0', '8'])
  const checkboxes = all('input[type=checkbox]')
  const confirm = () => act(async () => checkboxes.filter(box => !box.checked).forEach(box => box.click()))
  expect(node('select').value).toBe('')
  await change(node('select'), 'apply')
  await confirm()
  expect(button('登记并重新试算').disabled).toBe(false)
  await change(node('select'), 'exclude')
  expect(checkboxes.map(box => box.checked)).toEqual([true, false, false])
  expect(button('登记并重新试算').disabled).toBe(true)
  await confirm()
  await click('登记并重新试算')
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({
    packet_id: 'packet', expected_head_revision: 4, roster_binding: { ...packet.recommended_roster, independent_attested: true },
    exception_dispositions: [{ item_id: 'late', action: 'exclude' }],
  }))
})

test('a conflicting packet shows the witness and omits every registration control', async () => {
  const conflict = { left_layer_id: 'east', right_layer_id: 'all', target_scope: 'left', proof_status: 'counterexample_proved',
    witness_description: '资格判断冲突', typed_witness: { region: 'east' }, overlap_window: period }
  await mount(<Review item={study} packet={{ ...packet, rule_conflicts: [conflict] }} submit={vi.fn()} />)
  expect(node('[role=alert]').textContent).toContain('资格判断冲突')
  expect(container.textContent).not.toContain('登记并重新试算')
  expect(node('input, select, button')).toBeNull()
})

test('changing the period clears a preview and all decisions for the previous packet', async () => {
  const view = { ...registration, period }
  const item = { ...study, progress: { ...study.progress, registration: view },
    tables: { ...study.tables, roster: { name: '清单', table: 'stores', source_id: 'other',
      snapshot_id: 'fixed', column_order: ['day', 'id'] } } }
  responses['/learning/task/review-packet'] = packet
  await mount(<LearnRegistration item={item} view={view} blocked={false} submit={vi.fn()} />)
  const level = all('select').find(s => s.value === 'L2')
  await change(level, 'L3')
  await click('查看影响与例外')
  expect(JSON.parse(fetchMock.mock.lastCall[1].body)).toEqual({
    revision: 4, variant_index: 0, period, allow_empty_days: true,
    roster: { table: 'roster', day: 'day', keys: ['id'], date_kind: 'business_date' },
  })
  await change(node('.tg-gov-exception select'), 'apply')
  await act(async () => all('.tg-gov-checklist input').forEach(box => box.click()))
  expect(button('登记并重新试算').disabled).toBe(false)
  await change(node('input[type=date]'), '2026-02-02')
  expect(node('[aria-label="登记审核包"]')).toBeNull()
  expect(button('登记并重新试算')).toBeUndefined()
  expect(fetchMock).toHaveBeenCalledTimes(1)
})

test('table building preserves the two ratio inputs and business date binding', async () => {
  const load = vi.fn()
  await mount(<TableBuilder sources={[source]} load={load} />)
  const fill = (name, value) => change(node(`[name="${name}"]`), value)
  await fill('source', 'local')
  await fill('table', 'orders')
  expect(container.textContent).toContain('3 个字段')
  await fill('method', 'ratio')
  for (const [key, value] of Object.entries({ name: '转化率', key: 'conversion', amount: 'sales', exposure: 'visits',
    clock: 'day', owner: 'Owner', basis: '门店台账', population: '全部门店' })) await fill(key, value)
  await click('生成待审定义')
  const [{ model, binding }] = load.mock.calls[0]
  expect(model.formulas.result.inputs).toEqual(['a', 'b'])
  expect(binding.implementations[0].facts.records).toMatchObject({ table: 'orders', date_column: 'day', fields: { a: 'sales', b: 'visits' } })
})

test('native metric extraction forwards the original definition and notes', async () => {
  const load = vi.fn()
  responses['/import/metrics/a'] = { definition: draft.definition, notes: ['核对单位'] }
  await mount(<FromAsset sources={{ workflows: [], metrics: [{ id: 'a', name: '销售额', key: 'sales' }] }} load={load} />)
  await change(node('[name="metric"]'), 'a')
  await click('提取草案')
  expect(load).toHaveBeenCalledWith(draft.definition, ['核对单位'])
})

test('a confirmed trial reuses the signed period and hides submission for unresolved operations', async () => {
  const manual = vi.fn()
  const item = { ...study, proposal: {}, progress: { can_submit: true, verification: { trial_basis: true },
    registration: { ...registration, status: 'confirmed', confirmed_option: 'one', period } },
    trial: { feedback: { period, results: [{ display: '0元', inputs: { left: { value: 0 } },
      proof: { expected: 1, observed: 1, qualified: { left: 1 } } }] } } }
  await mount(<LearnTrial item={item} run={fn => fn()} manual={manual} review={vi.fn()} blocked={false} uncertain={{ status: 'unknown' }} />)
  expect(node('[aria-label="选择解释并送审"]')).toBeNull()
  expect(container.textContent).toContain('0元')
  await click('按登记期间重新试算')
  expect(manual).toHaveBeenCalledWith('/learning/task/trial', { period, revision: 4 })
  await mount(<LearnTrial item={{ ...item, historical: true }} blocked={false} />)
  expect(button('按登记期间重新试算')).toBeUndefined()
})

test('budget and recovery banners distinguish unknown usage from zero and omit dispatch metadata', async () => {
  const action = { action: 'first', usage: { kind: 'begin', rows: 5, read_unknown: true, dispatch: 'private_dispatch' } }
  const select = vi.fn()
  await mount(<><Progress item={{ revision: 1, progress: { status: 'budget' },
    resources: { used: { calls: 4, read_unknown: true }, remaining: { calls: 0 }, limits: { calls: 4 } } }} />
    <BeginRecovery actions={[action]} selected="" select={select} /></>)
  for (const label of ['额度用尽', '读取用量未知', '读取行数 至少 5']) expect(container.textContent).toContain(label)
  expect(container.innerHTML).not.toContain('private_dispatch')
  await act(async () => node('[value=first]').click())
  expect(select).toHaveBeenCalledWith('first')
})

test('platform KPIs stay scoped to the full response while route and exchange filters work independently', async () => {
  const scope = { tenant_id: 'north', space_id: 'warehouse' }
  const route = { ...scope, purpose: 'query', enabled_surfaces: ['chat_attribution'], rollback_routing_only: true,
    forbid_silent_fallback: true, updated_by: 'private_operator' }
  const record = { ...scope, format: 'wren_mdl_v1', format_version: '1', direction: 'import', equivalence: 'roundtrip_only',
    auto_published: false, losses: [], payload: { table: 'private_physical' } }
  const receipt = { ...scope, frozen_core_digest_before: 'a'.repeat(64), frozen_core_digest_after: 'a'.repeat(64),
    generality_zero_core_edits: true, correctness_floor_violations: 0, refusal_controls_verified: [],
    stages: ['learn', 'query_compare', 'multidim_discover', 'investigate_redirect', 'amend_restate', 'cutover_parity', 'exchange_roundtrip']
      .map(stage => ({ stage, passed: true, offline_verify_passed: true, zero_business_db_opens_on_verify: true,
        masking_clean: true, detail: 'private_stage', record_ids: ['private_record'] })) }
  Object.assign(responses, {
    '/v2/platform/cutover': { routes: [
      { ...route, entry_id: 'one', object_id: 'orders', writer_authority: 'tsm2' },
      { ...route, entry_id: 'two', object_id: 'visits', writer_authority: 'legacy' },
    ] },
    '/v2/platform/tenants/policies': { policies: [{ ...scope, max_concurrent_jobs: 5, max_daily_queries: 320, max_rows_per_query: 7000,
      max_model_calls_per_day: 0, allow_cross_tenant_read: false, allow_cross_tenant_template_share: false, allowed_source_ids: ['private_db'] }] },
    '/v2/exchange/records': { records: [
      { ...record, exchange_id: 'input', executable_in_tse: false },
      { ...record, exchange_id: 'output', direction: 'export', executable_in_tse: true },
    ] },
    '/v2/blind-acceptance/receipts': { receipts: [
      { ...receipt, case_id: 'ok', receipt_id: 'a', accepted: true },
      { ...receipt, case_id: 'failed', receipt_id: 'b', accepted: false },
    ] },
  })
  await mount(<PlatformCutover catalog={catalog} onRefresh={vi.fn()} />)
  const kpis = () => all('.tg-kpi-value').map(value => value.textContent)
  expect(kpis()).toEqual(['1 / 2', '1', '2', '1 / 2'])
  expect(node('[aria-label="平台运营概览"]').textContent).toContain('TSE 可执行 1 条')
  expect(all('[aria-label="盲验阶段核对"] > li', node('[aria-label="冻结核心盲验回执"] article'))).toHaveLength(7)
  expect(container.innerHTML).not.toContain('private_')
  const routes = node('[aria-label="统一入口路由"]')
  const exchanges = node('[aria-label="语义交换预览"]')
  await click('legacy', routes)
  expect(routes.textContent).toContain('visits')
  expect(routes.textContent).not.toContain('orders')
  await change(node('input', routes), 'ORDERS')
  expect(routes.textContent).toContain('没有匹配的记录')
  await click('全部', routes)
  expect(all('tbody tr', routes)).toHaveLength(1)
  await click('TSE 可执行', exchanges)
  expect(all('article', exchanges)).toHaveLength(1)
  expect(node('article', exchanges).textContent).toContain('output')
  await change(node('input', exchanges), 'private_physical')
  expect(all('article', exchanges)).toHaveLength(0)
  expect(kpis()).toEqual(['1 / 2', '1', '2', '1 / 2'])
  expect(fetchMock).toHaveBeenCalledTimes(4)
})

test('version filtering preserves an open control draft and conflict witnesses screen restricted keys', async () => {
  await modeling()
  await click('发布版本')
  const details = node('article details')
  await act(async () => { details.open = true; details.dispatchEvent(new Event('toggle')) })
  const opBox = node('input[name=operation]', details)
  await act(async () => opBox.click())
  await change(node('input[name=reason]', details), '现场核对中')
  await click('历史')
  expect(all('article')).toHaveLength(1)
  await click('全部')
  const restored = node('article details')
  expect(restored.open).toBe(true)
  expect(node('input[name=reason]', restored).value).toBe('现场核对中')
  expect(node('input[name=operation]', restored).checked).toBe(true)

  const witnessHtml = renderToStaticMarkup(<Review item={study} packet={{
    ...packet,
    rule_conflicts: [{
      overlapping_domain_digest: 'd', left_layer_id: 'L1', right_layer_id: 'L2', target_scope: 'left',
      proof_status: 'counterexample_proved', witness_description: '规则冲突示例',
      typed_witness: { day: '2026-01-01', private_binding: 'QA_WITNESS', source_pins: { a: 'LEAK_PIN' } },
    }],
  }} submit={vi.fn()} />)
  expect(witnessHtml).toContain('2026-01-01')
  expect(witnessHtml).not.toMatch(/QA_WITNESS|private_binding|LEAK_PIN/)
})
