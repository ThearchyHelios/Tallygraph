// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { useAuth } from '../../store/auth'
import { SemanticQuestion } from './Ask'
import { executionFields } from './AskReview'
import { Definition, ErrorLine, PlanView, Table } from './common'
import { CompositeDiscovery } from './CompositeDiscovery'
import { exampleQuery, QueryForm, settings } from './QueryForm'
import TallyPage from './TallyPage'

const actor = { verified: true, mode: 'local', username: 'tester', role: 'user', groups: [] }
const release = {
  release_id: 'r1', name: '产量', version: 2, binding_key: 'factory', owner: '运营', basis: '班报',
  active: true, paused: false, uses: ['explore'], operations: ['C01', 'C02', 'C05', 'C08'], additive: true,
  dimensions: { line: { label: '产线' }, shift: { label: '班次' } }, references: {}, paths: [{ key: 'main', kind: 'tables' }],
  calendar: { zone: 'UTC', cutoff: '08:00', closed_through: '2026-12-22' },
}
const period = { start: '2026-12-22', end: '2026-12-23' }
const windowFor = (start, end) => ({ start, end, zone: 'UTC', from: start + 'T08:00:00Z', until: end + 'T08:00:00Z' })
const plan = {
  plan_id: 'plan1', selected: 'main', status: 'ready',
  windows: { target: windowFor(period.start, period.end), reference: windowFor('2026-12-15', '2026-12-16') },
  choices: [{ key: 'main', kind: 'tables', queries: 2, checks: [], routes: [] }],
  needs: [{ operation: 'C01', required: true, materials: ['精确原值'] }],
}
const provider = { id: 'm', name: '测试模型', model: 'test', host: 'model.example', destination: 'test-destination' }

let container, root, replies, posts, originalAuth
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  originalAuth = useAuth.getState()
  originalAuth.set(actor)
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  posts = []
  replies = {
    '/api/auth/me': actor,
    '/api/tally/catalog': { releases: [release], builder: false, admin: false },
    '/api/tally/models': { providers: [provider] },
    '/api/tally/plan': plan,
    '/api/tally/execute': { id: 'result' },
  }
  vi.stubGlobal('fetch', async (url, init) => {
    const body = init.body && JSON.parse(init.body)
    if (init.method === 'POST') posts.push([url, body])
    const reply = replies[url]
    if (!reply) throw new Error('Unexpected request ' + url)
    return Response.json(typeof reply === 'function' ? reply(body) : reply)
  })
})

afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  useAuth.setState(originalAuth, true)
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const one = selector => container.querySelector(selector)
const all = selector => Array.from(container.querySelectorAll(selector))
const button = label => all('button').find(b => b.textContent.trim() === label)
const click = node => act(async () => node.click())
const mount = child => act(async () => root.render(<MemoryRouter initialEntries={['/tally']}>{child}</MemoryRouter>))
const shell = () => mount(<Routes>
  <Route path="/tally/:section?" element={<TallyPage />} />
  <Route path="/tally/records/result" element={<p>已打开原件</p>} />
</Routes>)
const change = (node, value) => act(async () => {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'value').set.call(node, value)
  node.dispatchEvent(new Event(node.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }))
})

test('groups navigation by role and scope and keeps the analysis tab current across both modes', async () => {
  replies['/api/tally/catalog'] = { builder: true, admin: true, releases: [
    { ...release, inquiry_scopes: { day: {} } }, { ...release, release_id: 'r2', paused: true },
  ] }
  await shell()
  const groups = all('nav[aria-label="语义与归因"] [role="group"]')
  expect(groups.map(g => g.getAttribute('aria-label'))).toEqual(['分析', '资产与复核', '治理与平台'])
  expect(groups.map(g => Array.from(g.querySelectorAll('a'), a => a.textContent))).toEqual([
    ['查询与归因', '计划与多维排查', '多轮调查', '单点调查'], ['历史与复核', '监控', '报告交付'], ['建模与发布', '平台切换'],
  ])
  expect(one('header').textContent).toContain('1 个可用指标')
  expect(one('header [aria-label="快速问数"]').getAttribute('href')).toBe('/tally/ask')
  const mode = '[aria-label="查询方式"] a'
  expect(one(mode + '[aria-current=page]').textContent).toBe('结构化条件查询')
  await click(one(mode + '[href="/tally/ask"]'))
  expect(one(mode + '[aria-current=page]').textContent).toBe('自然语言问数')
  expect(one('nav a[aria-current=page]').textContent).toBe('查询与归因')
  expect(one('[aria-current=step]').textContent).toContain('提问与模型授权')
  await click(one(mode + '[href="/tally"]'))
  expect(one('form[aria-label="选择查询条件"]')).toBeTruthy()
  expect(posts).toEqual([])
})

test('readers without releases see the access guidance without privileged or scoped actions', async () => {
  replies['/api/tally/catalog'].releases = []
  await shell()
  expect(container.textContent).toContain('请联系口径负责人')
  for (const label of ['从已有数据建模', '导入并分析示例', '单点调查', '建模与发布']) expect(container.textContent).not.toContain(label)
  expect(one('a[href="/tally/ask"]')).toBeNull()
})

test('the factory illustration is local until an administrator imports, plans and runs the example', async () => {
  replies['/api/tally/catalog'] = { releases: [], builder: true, admin: true }
  replies['/api/tally/examples/factory'] = release
  await shell()
  for (const label of ['确定性口径', '精确归因反抵消', '零业务库离线复核', '1050 工厂', '辛普森悖论', '66%', '56%'])
    expect(container.textContent).toContain(label)
  expect(one('.tg-welcome a').getAttribute('href')).toBe('/tally/models')
  await click(button('产能占比'))
  expect(one('table').textContent).toContain('75%')
  expect(posts).toEqual([])
  await click(button('导入并分析示例'))
  const request = exampleQuery(release)
  expect(posts).toEqual([
    ['/api/tally/examples/factory', {}], ['/api/tally/plan', request],
    ['/api/tally/execute', { request, plan_id: plan.plan_id, key: expect.any(String) }],
  ])
  expect(container.textContent).toContain('已打开原件')
})

test('presets retain the inclusive through date, invalidate old plans and summarize the active budgets', async () => {
  const onPlan = vi.fn()
  await mount(<QueryForm releases={[release]} onPlan={onPlan} />)
  const limits = one('details')
  expect(limits.open).toBe(false)
  expect(limits.querySelector('summary').textContent).toContain('50,000 行 · 8 次查询')
  await click(limits.querySelector('summary'))
  await change(one('[name=rows]'), '600')
  await change(one('[name=queries]'), '3')
  await click(limits.querySelector('summary'))
  expect(limits.querySelector('summary').textContent).toContain('600 行 · 3 次查询')
  await click(button('近 7 天'))
  expect(one('[name=from]').value).toBe('2026-12-16')
  expect(one('[name=through]').value).toBe('2026-12-22')
  await change(one('[name=reference]'), 'previous')
  await click(one('[name=group][value=line]'))
  await click(one('[name=operation][value=C05]'))
  await click(button('预览计划'))
  expect(onPlan).toHaveBeenCalledWith(expect.objectContaining({
    period: { start: '2026-12-16', end: '2026-12-23' }, reference: { kind: 'actual', previous: true },
    row_budget: 600, query_budget: 3, groups: ['line'], operations: ['C05'],
  }))
  expect(button('执行查询').disabled).toBe(false)
  await click(button('单日'))
  expect(one('[name=from]').value).toBe('2026-12-22')
  expect(button('执行查询')).toBeUndefined()
  expect(posts).toHaveLength(1)
})

test('partial and inherited queries require fresh acknowledgements for each preview', async () => {
  replies['/api/tally/plan'] = { ...plan, status: 'partial' }
  const seed = { ...settings(), release_id: release.release_id, period, reference: null, filters: [], question: '产量' }
  const onDone = vi.fn()
  await mount(<QueryForm releases={[release]} seed={seed} onDone={onDone} />)
  for (let i = 0; i < 2; i++) {
    await click(button('预览计划'))
    expect(one('[name=partial]').checked).toBe(false)
    expect(one('[name=confirmed]').checked).toBe(false)
    await click(one('[name=partial]'))
    expect(button('执行查询').disabled).toBe(true)
    await click(one('[name=confirmed]'))
    expect(button('执行查询').disabled).toBe(false)
    if (!i) await click(button('取消计划，重新预览'))
  }
  await click(button('执行查询'))
  expect(posts.at(-1)).toEqual(['/api/tally/execute', { request: seed, plan_id: 'plan1', allow_partial: true, key: expect.any(String) }])
  expect(onDone).toHaveBeenCalledWith({ id: 'result' })
})

test('discovery discloses optional evidence and cannot execute a preview after a preset changes', async () => {
  const graph = { ...release, graph_format: 'tallygraph/2', supports_as_of: true }
  replies['/api/tally/v2/plan-analysis'] = {
    plan_id: 'composite',
    analysis_plan: {
      complete: true, goal: { goal: 'multi_dim_discover' }, pruned_dominated: [], rejected_methods: [],
      selected_steps: ['C01', 'C04', 'C08'].map(operation => ({ step_id: operation, operation, groups: [], reused_observations: [] })),
    },
    axis_discovery: { common_axes: [], rejected_axes: [] },
  }
  await mount(<CompositeDiscovery releases={[graph]} />)
  expect(one('details').open).toBe(false)
  await click(one('summary'))
  expect(one('input[type=datetime-local]')).toBeTruthy()
  await change(one('input[placeholder="填写同一发布的原件编号"]'), ' record1 ')
  await click(button('预览分析计划'))
  expect(posts[0][1].reuse_record_ids).toEqual(['record1'])
  expect(button('确认并执行').disabled).toBe(false)
  await click(button('近 14 天'))
  expect(button('确认并执行')).toBeUndefined()
  expect(all('input[type=date]').slice(0, 2).map(input => input.value)).toEqual(['2026-12-09', '2026-12-23'])
  await click(button('使用前一等长期间'))
  expect(all('input[type=date]').slice(2).map(input => input.value)).toEqual(['2026-11-25', '2026-12-09'])
  expect(posts).toHaveLength(1)
})

async function startAsk() {
  const question = '甲线 产量'
  const preview = {
    schema: 4, text: question, release_id: release.release_id, version: release.version, learned: false,
    zone: 'UTC', today: new Date().toISOString().slice(0, 10), previous: null, summary: ['按产线查询'],
    segments: [
      { id: 'z', start: 0, end: 2, quote: '甲线', use: '筛选', meaning: '产线 A', destination: '来源范围' },
      { id: 'a', start: 3, end: 5, quote: '产量', use: '指标', meaning: '生产件数', destination: '指标' },
    ],
    execution: { ...Object.fromEntries(Object.keys(executionFields).map(k => [k, null])), metric: '产量', period },
  }
  const now = Date.now()
  const confirmation = { token: 'private-token', execution_id: 'whole', expires_at: new Date(now + 120000).toISOString() }
  const request = { question, release_id: release.release_id, period, source_ids: ['one'], implementation: 'from-server' }
  const accepted = {
    schema: 4, preview, request, reading: {}, routes: [], summary: preview.summary, audit: {},
    previous: null, prior: null, manifest: 'm', request_hash: 'hash',
    confirmation: {
      preview_id: 'p', event_id: 'e', actor: actor.username, proposal_hash: 'h', execution_id: 'whole',
      issued_at: new Date(now - 2000).toISOString(), confirmed_at: new Date(now).toISOString(),
      decision: 'accept', segment_ids: ['z', 'a'],
    },
  }
  replies['/api/tally/understand'] = body => body.confirmation ? accepted : { preview, confirmation }
  const onDone = vi.fn()
  await mount(<SemanticQuestion initial={question} releases={[release]} scope={['one']} onDone={onDone} />)
  await change(all('.tg-ask select').at(-1), provider.id)
  expect(button('核对问题和计算范围').disabled).toBe(true)
  const consent = one('input[type=checkbox]')
  expect(consent.checked).toBe(false)
  await click(consent)
  await click(button('核对问题和计算范围'))
  expect(one('[aria-current=step]').textContent).toContain('逐段语义核对')
  expect(container.textContent).not.toContain(confirmation.token)
  return { confirmation, request, onDone }
}

test('Ask requires each segment and the entire meaning, then executes only the reviewed server request', async () => {
  const { request, onDone } = await startAsk()
  expect(posts[0][1].consent).toEqual({ provider: provider.id, destination: provider.destination, approved: true })
  expect(all('mark').map(node => node.textContent)).toEqual(['甲线', '产量'])
  expect(container.textContent).toContain('已核对 0 / 2 段')
  const [first, second, whole] = all('.tg-confirm input')
  const accept = button('确认并生成计划')
  expect(whole.disabled).toBe(true)
  await click(second)
  expect(container.textContent).toContain('已核对 1 / 2 段')
  await click(first)
  expect(whole.checked).toBe(false)
  expect(accept.disabled).toBe(true)
  await click(whole)
  await click(first)
  expect(whole.checked).toBe(false)
  expect(accept.disabled).toBe(true)
  await click(first)
  await click(whole)
  expect(posts).toHaveLength(1)
  await click(accept)
  expect(posts[1][1].confirmation).toEqual({
    token: 'private-token', decision: 'accept', execution_id: 'whole', segment_ids: ['z', 'a'],
  })
  expect(posts[2]).toEqual(['/api/tally/plan', request])
  expect(one('[aria-current=step]').textContent).toContain('复核计划并执行')
  expect(one('.tg-reviewed .tg-status-pill').textContent).toBe('可执行')
  await click(button('按复核后的请求执行计算'))
  expect(posts[3]).toEqual(['/api/tally/execute', { request, plan_id: 'plan1', key: expect.any(String), allow_partial: false }])
  expect(onDone).toHaveBeenCalledWith({ id: 'result' })
  expect(one('input[type=checkbox]').checked).toBe(false)
})

test('rejecting a proposal sends no segment approvals and clears model consent', async () => {
  const { confirmation } = await startAsk()
  replies['/api/tally/understand'] = { rejected: true }
  await click(one('.tg-confirm input'))
  await click(button('拒绝本次提议'))
  expect(posts).toHaveLength(2)
  expect(posts[1][1].confirmation).toEqual({ token: confirmation.token, decision: 'reject' })
  expect(one('.tg-confirm')).toBeNull()
  expect(one('input[type=checkbox]').checked).toBe(false)
})

test.each(['edit', 'expiry', 'account'])('Ask discards pending approval on %s without another submission', async cause => {
  const { confirmation } = await startAsk()
  await click(one('.tg-confirm input'))
  if (cause === 'edit') await change(one('textarea'), '乙线 产量')
  if (cause === 'expiry') {
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse(confirmation.expires_at))
    await act(async () => window.dispatchEvent(new Event('focus')))
    expect(container.textContent).toContain('本次复核已失效')
  }
  if (cause === 'account') await act(async () => useAuth.getState().set({ ...actor, username: 'different' }))
  expect(one('.tg-confirm')).toBeNull()
  expect(one('[aria-current=step]').textContent).toContain('提问与模型授权')
  expect(all('input:checked')).toHaveLength(0)
  expect(button('核对问题和计算范围').disabled).toBe(true)
  expect(posts).toHaveLength(1)
})

test('the plan distinguishes windows, path violations, optional materials and blocked status', async () => {
  const violation = { operation: 'C02', state: 'violated', message: '缺少成员身份' }
  const choice = { ...plan.choices[0], checks: [violation, violation],
    routes: [{ side: 'target', fact: '产量', constraint: { dimension: '产线', op: 'in', members: ['甲'] }, applied_to: 'line' }] }
  const partial = { ...plan, status: 'partial', choices: [choice],
    needs: [...plan.needs, { operation: 'C02', required: false, materials: ['分组结果'] }] }
  await mount(<PlanView plan={partial} />)
  expect(one('.tg-status-pill').dataset.tone).toBe('caution')
  for (const label of ['实际参照', '本期', '2026-12-15', '2026-12-22', '选中', '精确原值', '分组（可选）', '分组结果'])
    expect(container.textContent).toContain(label)
  expect(container.textContent.match(/缺少成员身份/g)).toHaveLength(1)
  await click(one('summary'))
  expect(one('details').textContent).toContain('产线 纳入 甲')
  await mount(<PlanView plan={{ ...plan, status: 'blocked', selected: null }} />)
  expect(one('.tg-status-pill').textContent).toBe('路径受限')
  expect(container.textContent).not.toContain('选中')
})

test('definitions keep formula operands in order and tables remain keyboard-focusable named regions', async () => {
  const formulas = Object.fromEntries(['divide', 'multiply', 'add', 'subtract'].map(op => [op, { op, label: op, inputs: ['a', 'b'] }]))
  const measures = { a: { label: '实际' }, b: { label: '计划' } }
  await mount(<>
    <Definition release={{ ...release, formula: true, formulas, measures }} />
    <Table title="本期产量" headers={['产线', '件数']}><tr><th scope="row">甲</th><td>9</td></tr></Table>
    <ErrorLine message="未通过复核" />
  </>)
  expect(all('.tg-equation').map(row => row.textContent.split('=')[1].trim().split('分母')[0]))
    .toEqual(['实际÷计划', '实际×计划', '实际+计划', '实际−计划'])
  const table = one('table').closest('[role=region]')
  expect(table.tabIndex).toBe(0)
  expect(document.getElementById(table.getAttribute('aria-labelledby')).textContent).toBe('本期产量')
  expect(all('thead th[scope=col]')).toHaveLength(2)
  expect(one('[role=alert]').textContent).toBe('未通过复核')
})
