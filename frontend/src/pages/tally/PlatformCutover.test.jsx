// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import TallyPage from './TallyPage'
import { PlatformCutover } from './PlatformCutover'

const scope = { tenant_id: 'TenantA', space_id: 'Workspace' }
const entry = { ...scope, object_id: 'objectA', purpose: 'query', entry_id: 'routeA', writer_authority: 'tsm2',
  revision: 4, enabled_surfaces: ['gateway_mcp_a2a', 'chat_attribution'], forbid_silent_fallback: true, rollback_routing_only: true }
const policy = { ...scope, max_concurrent_jobs: 5, max_daily_queries: 320, max_rows_per_query: 7000,
  max_model_calls_per_day: 0, allow_cross_tenant_read: false, allow_cross_tenant_template_share: false,
  allowed_actor_ids: ['private_actor'], allowed_source_ids: ['private_source'] }
const loss = { element_path: 'term', feature: 'criterion', reason: '需要补充条件', severity: 'blocking', affected_operations: ['C01'] }
const record = { ...scope, exchange_id: 'exchangeA', format: 'wren_mdl_v1', format_version: '0.9.0', direction: 'import',
  equivalence: 'roundtrip_only', executable_in_tse: false, auto_published: false, payload: { key: 'private_payload' },
  losses: [loss, { ...loss, affected_operations: ['C04'] }, { ...loss, severity: 'scoped', reason: '限定范围' },
    { ...loss, severity: 'info', reason: '保留原定义' }] }
const stage = { stage: 'learn', passed: true, offline_verify_passed: true, zero_business_db_opens_on_verify: true,
  masking_clean: true, record_ids: ['private_id'], detail: 'private_detail' }
const receipt = { ...scope, case_id: 'caseA', receipt_id: 'blindA', receipt_digest: 'a'.repeat(64), stages: [stage],
  refusal_controls_verified: ['scope_denied', 'unmapped_filter'], accepted: true, generality_zero_core_edits: true,
  frozen_core_digest_before: 'f'.repeat(64), frozen_core_digest_after: 'f'.repeat(64), correctness_floor_violations: 0 }
const proof = { verified: true, scope: 'offline', receipt_id: 'blindA', case_id: 'caseA',
  receipt_digest: receipt.receipt_digest, frozen_core_digest: receipt.frozen_core_digest_before,
  accepted: true, generality_zero_core_edits: true }
const prefix = '/api/tally/v2/'
const verifyPath = 'blind-acceptance/receipts/blindA/verify'
const rollbackPath = 'platform/cutover/rollback'
const reader = { admin: false, builder: false, releases: [] }
let container, root, responses, refresh, request

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  refresh = vi.fn()
  responses = {
    'platform/cutover': { routes: [entry, { ...entry, entry_id: 'legacy', writer_authority: 'legacy' }] },
    'platform/tenants/policies': { policies: [policy] }, 'exchange/records': { records: [record] },
    'blind-acceptance/receipts': { receipts: [receipt] }, [verifyPath]: proof, [rollbackPath]: { writer_authority: 'legacy' },
  }
  request = vi.fn(async url => {
    const body = url === '/api/tally/catalog' ? reader : responses[url.slice(prefix.length)]
    if (!body) return Response.json({ detail: '无法复核' }, { status: 409 })
    return Response.json(body)
  })
  vi.stubGlobal('fetch', request)
})
afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const mount = async (roles = {}) => act(async () => {
  root.render(<PlatformCutover catalog={{ ...reader, ...roles }} onRefresh={refresh} />)
})
const button = label => Array.from(container.querySelectorAll('button')).find(node => node.textContent === label)
const click = async label => act(async () => button(label).click())
const posts = () => request.mock.calls.filter(([, init]) => init.method === 'POST')
  .map(([url, init]) => [url, JSON.parse(init.body)])

test('the platform tab is a reader-accessible TallyPage destination alongside existing routes', async () => {
  const scroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollTo')
  HTMLElement.prototype.scrollTo = vi.fn()
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={['/tally/platform']}>
      <Routes><Route path="/tally/:section" element={<TallyPage />} /></Routes>
    </MemoryRouter>))
    expect(container.querySelector('nav a[aria-current="page"]').textContent).toBe('平台切换')
    for (const label of ['查询与归因', '计划与多维排查', '多轮调查', '历史与复核', '统一入口路由', '冻结核心盲验回执'])
      expect(container.textContent).toContain(label)
  } finally {
    if (scroll) Object.defineProperty(HTMLElement.prototype, 'scrollTo', scroll)
    else delete HTMLElement.prototype.scrollTo
  }
})

test('shows scoped limits, routes, governance and merged operation losses without private payloads', async () => {
  await mount()
  const text = container.textContent
  for (const label of ['TenantA', 'Workspace', 'objectA', 'query', 'tsm2', 'legacy', 'gateway_mcp_a2a', 'chat_attribution',
    '禁止静默回退', '仅回退路由', '跨租户读取已禁止', '跨租户模板共享已禁止', 'wren_mdl_v1', '0.9.0',
    'roundtrip_only', 'TSE 不可执行', 'auto_published: false', '治理复核', 'blocking', 'scoped', 'info', 'C01、C04',
    'caseA', '核心零改动', '主动学习', '离线验真通过', '零业务库访问', '脱敏通过', 'scope_denied', 'unmapped_filter',
    '正确性底线违规 0 次']) expect(text).toContain(label)
  const limits = container.querySelectorAll('[aria-label="租户策略与配额"] td')
  expect([...limits].slice(0, 4).map(td => td.textContent)).toEqual(['5', '320', '7000', '0'])
  expect(text.match(/需要补充条件/g)).toHaveLength(1)
  expect(text).not.toContain('private_')
  expect(button('回退到 legacy')).toBeUndefined()
  expect(posts()).toEqual([])
})

test('renders screened loss paths and distinct public aliases without exposing model sources', async () => {
  const physical = 'p_0b09055381_parcel_sla'
  responses['exchange/records'] = { records: [{
    ...record, payload: { source_payload: { models: [{ name: physical, tableReference: { table: physical } }] } },
    losses: ['models[0]', 'losses[1]', 'DailyActivity'].map(element_path =>
      ({ ...loss, element_path, feature: 'missing_primary', reason: '模型需要完整、可核实的主键。' })),
  }] }
  await mount()
  expect(container.innerHTML).not.toContain(physical)
  for (const label of ['models[0]', 'losses[1]', 'DailyActivity', 'blocking', 'missing_primary', '模型需要完整、可核实的主键。', 'C01'])
    expect(container.textContent).toContain(label)
})

test.each([{ builder: true }, { admin: true }])('only the current tsm2 assignment can be rolled back by %j', async role => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
  await mount(role)
  expect(container.textContent.match(/回退到 legacy/g)).toHaveLength(1)
  await click('回退到 legacy')
  expect(posts()).toEqual([])
  await click('回退到 legacy')
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(posts()).toEqual([[prefix + rollbackPath, { ...scope, entry_id: 'routeA', object_id: 'objectA',
    purpose: 'query', expected_revision: 4 }]])
  expect(refresh).toHaveBeenCalledTimes(1)
})

test('a reader verifies the exact receipt offline and a failed recheck clears the success status', async () => {
  await mount()
  await click('离线复核')
  expect(posts()).toEqual([[prefix + verifyPath, {}]])
  expect(container.textContent).toContain('回执离线复核通过')
  responses[verifyPath] = { ...proof, receipt_digest: 'b'.repeat(64) }
  await click('离线复核')
  expect(container.textContent).not.toContain('回执离线复核通过')
  expect(container.querySelector('[role=alert]').textContent).toContain('复核结果与当前回执不一致')
})

test('displays stage failures, drift and a negative verdict independently from proof integrity', async () => {
  responses['blind-acceptance/receipts'] = { receipts: [{ ...receipt, accepted: false,
    frozen_core_digest_after: 'b'.repeat(64), generality_zero_core_edits: false, correctness_floor_violations: 2,
    stages: [{ ...stage, passed: false, offline_verify_passed: false, zero_business_db_opens_on_verify: false, masking_clean: false }] }] }
  responses[verifyPath] = { ...proof, accepted: false, generality_zero_core_edits: false }
  await mount()
  await click('离线复核')
  for (const label of ['验收未通过', '核心漂移', '正确性底线违规 2 次', '离线验真未通过', '复核访问了业务库',
    '脱敏未通过', '回执离线复核通过']) expect(container.textContent).toContain(label)
  expect(container.textContent).not.toContain('核心零改动')
})

test('one failed panel leaves the other readouts usable', async () => {
  delete responses['exchange/records']
  responses['platform/cutover'] = { routes: [] }
  await mount()
  expect(container.querySelector('[role=alert]')).toBeTruthy()
  expect(container.textContent).toContain('暂无可见记录')
  expect(container.textContent).toContain('跨租户读取已禁止')
  expect(button('离线复核')).toBeTruthy()
})
