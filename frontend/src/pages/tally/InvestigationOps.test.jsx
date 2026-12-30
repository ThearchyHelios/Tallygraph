// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { History } from './History'
import { InvestigationDeskV4, InvestigationV4, KnowledgeDiff } from './InvestigationV4'
import { InquiryDesk, InvestigationResult } from './Inquiry'
import { Probe } from './Probe'
import { Correction, Inbox, Issue, Report } from './Report'
import { RegisterWatch, Watches } from './Watch'
import { QueryPicker, RunRecords, SaveWorkflow } from './Workflow'

const at = '2026-01-03T00:00:00Z'
const period = { start: '2026-01-01', end: '2026-01-03' }
const edition = 'tae.investigation/4.0.0'
const release = {
  name: '产能', version: 2, active: true, release_id: 'rel', uses: ['investigation', 'report'], operations: ['C09'],
  calendar: { zone: 'Asia/Shanghai', cutoff: '06:00' }, format: 'number', digits: 2, unit: '件',
}
const analysis = {
  id: 'base', owned: true, kind: 'analysis', created_at: at, release,
  request: { period, operations: ['C01'] }, analysis: { claims: [] },
}
const plan = {
  subject: '二号线', plan_revision: 2, known_at: at, window_start: '2026-01-01T00:00:00Z', window_end: at,
  release_id: 'rel', envelope_digest: 'seal', budget: { max_rounds: 6, max_queries: 12, max_rows: 50000, max_model_calls: 8 },
  consumed: { rounds_used: 1, queries_used: 1, rows_read: 22, model_calls_used: 0 },
  causal_boundary: { disclosure: '不估算因果份额' }, unknown_alternatives_notice: '保留其他未知机制',
  hypotheses: [{ hypothesis_id: 'A', is_definition_defect: true, label: '口径变化', status: 'active',
    predictions: [{ direction: 'unobserved', prediction_id: '预测甲', target_role: '信号', expected_outcome: 'present',
      distinct_independent_origins: 0, support_refs: [], refute_refs: [] }] }],
  steps: [{ action_kind: 'log_probe', round_number: 1, target_hypothesis_ids: ['A'], probe_result_id: 'probe',
    discriminating_prediction_ids: ['预测甲'] }],
  probes: [{ probe_id: 'probe', support_count: 0, refute_count: 0, events: ['private_event'],
    coverage_proof: { proof_id: 'proof', known_at: at, source_id: 'private_source', statement_digest: 'private_statement',
      obligation_proven: true, visibility_proven: true, closed_watermark_proven: true, detection_capability_proven: true,
      absent_refutation_allowed: true, truncated: false, gaps: [] } }],
  redirects: [], claim_pauses: [], material_updates: [], amendment_proposals: [],
}
const record = { id: 'investigation', edition, investigation: plan, notices: [] }
const row = (id, name, kind = 'analysis') => ({ id, name, kind, version: 2, period, created_at: at, owned: true })
let container, root, responses, request
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  responses = {}
  request = vi.fn(async path => {
    const data = responses[path.replace(/^\/api\/tally/, '')]
    return data ? Response.json(data) : Response.json({ detail: '未配置测试响应' }, { status: 404 })
  })
  vi.stubGlobal('fetch', request)
})
afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.unstubAllGlobals()
})

const mount = node => act(async () => root.render(<MemoryRouter>{node}</MemoryRouter>))
const one = selector => container.querySelector(selector)
const all = selector => [...container.querySelectorAll(selector)]
const button = label => all('button').find(el => el.textContent.trim() === label)
const click = label => act(async () => button(label).click())
const change = (selector, value) => act(async () => {
  const el = one(selector)
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value').set.call(el, value)
  el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }))
})
const search = value => change('input[type="search"]', value)
const links = () => all('tbody a').map(a => a.getAttribute('href'))
const counts = () => all('.tg-kpi-value').map(el => el.textContent)
const paths = () => request.mock.calls.map(([path]) => path)
const posts = () => request.mock.calls.filter(([, init]) => init.method === 'POST')
  .map(([path, init]) => [path, JSON.parse(init.body)])

test('offline verification is tied to the displayed envelope and clears stale success on failure', async () => {
  const path = '/v2/investigations/v4/investigation/verify'
  responses[path] = { id: record.id, verified: true, scope: 'offline', envelope_digest: 'seal' }
  await mount(<InvestigationV4 record={record} builder={false} />)
  expect(one('.tg-v4-hyp-grid').textContent).toContain('定义缺陷')
  expect(all('.tg-v4-conditions li')).toHaveLength(4)
  expect(container.textContent).toContain('模型调用')
  expect(container.innerHTML).not.toContain('private_')
  expect(button('核验下一轮')).toBeUndefined()
  await click('离线复核')
  expect(posts()).toEqual([['/api/tally' + path, {}]])
  expect(one('[role=status]').textContent).toContain('封存核验通过')
  responses[path].envelope_digest = 'other'
  await click('离线复核')
  expect(container.textContent).not.toContain('封存核验通过')
  expect(one('[role=alert]').textContent).toContain('与当前原件不一致')
})

test('only authorized builders load mapping fields, and late evidence requires a later cutoff', async () => {
  responses['/records?kind=investigation'] = { records: [] }
  responses['/sources'] = { sources: [] }
  responses['/models'] = { providers: [] }
  const desk = (builder, paused = false) => <InvestigationDeskV4 catalog={{ builder, releases: [{ ...release, paused }] }} />
  await mount(desk(false))
  await mount(desk(true, true))
  expect(paths()).toEqual(['/api/tally/records?kind=investigation'])
  expect(container.textContent).not.toContain('只读日志')
  await mount(desk(true))
  expect(all('legend').map(el => el.textContent)).toEqual([
    '1. 调查范围与指标', '2. 只读日志源与字段映射', '3. 四项覆盖前提核验', '4. 竞争假设配置',
  ])
  const onDone = vi.fn()
  responses['/v2/investigations/v4/investigation/advance'] = { id: 'new' }
  await mount(<InvestigationV4 record={record} builder onDone={onDone} />)
  await change('input[type=datetime-local]', '2026-01-01T00:00')
  expect(button('复核迟到证据').disabled).toBe(true)
  await change('input[type=datetime-local]', '2026-01-10T00:00')
  await click('复核迟到证据')
  expect(posts()[0][1]).toMatchObject({ probe_id: 'probe', rounds: 1, material_update: {
    kind: 'late_arriving_evidence', preserves_prior_comparison: true, prior_known_at: at,
    new_known_at: new Date('2026-01-10T00:00').toISOString(),
  } })
  expect(onDone).toHaveBeenCalledWith({ id: 'new' })
})

test('claim pauses require a reviewed preview digest and keep the proposal patch out of the DOM', async () => {
  const draft = { proposal_id: 'draft', pause_id: 'hold', status: 'draft_proposal', proposed_patch: { name: 'private_patch' } }
  const investigation = { ...plan, amendment_proposals: [draft], claim_pauses: [
    { pause_id: 'hold', defect_hypothesis_id: 'A', affected_record_ids: ['held'], preserved_record_ids: ['ready'] },
  ] }
  const diff = { diff_digest: 'reviewed', invalidated_record_ids: [], preserved_record_ids: ['ready'],
    local_exceptions_preserved: [], changes: ['added', 'removed', 'modified', 'conflict'].map(change_kind =>
      ({ path: change_kind, change_kind, base_value: '原规则', local_value: '本地',
        proposed_value: { rules: [{ label: '建议规则', private_binding: '内部物理列' }] } })), has_conflicts: true }
  responses['/v2/amendments'] = { amendments: [draft] }
  responses['/v2/amendments/draft/preview-diff'] = diff
  responses['/v2/amendments/draft/submit'] = { linked_study_id: 'study' }
  await mount(<InvestigationV4 record={{ ...record, investigation }} builder />)
  expect(button('核验下一轮')).toBeUndefined()
  expect(button('提交建模复核')).toBeUndefined()
  await click('预览三方差异')
  expect(all('tbody .tg-status-pill').map(el => el.textContent)).toEqual(['新增', '移除', '修改', '冲突'])
  expect(container.textContent).toContain('仍暂停的原件 · 1')
  expect(container.textContent).toContain('建议规则')
  expect(container.textContent).not.toContain('内部物理列')
  expect(container.innerHTML).not.toContain('private_')
  expect(button('提交建模复核').disabled).toBe(true)
  await act(async () => one('input[type=checkbox]').click())
  await click('预览三方差异')
  expect(button('提交建模复核').disabled).toBe(true)
  await act(async () => one('input[type=checkbox]').click())
  await click('提交建模复核')
  expect(posts().at(-1)).toEqual(['/api/tally/v2/amendments/draft/submit', { approved: true, diff_digest: 'reviewed' }])
  expect(container.textContent).toContain('已提交建模任务')
})

test('history combines case insensitive full IDs with kinds, distinguishing V4 from single investigations locally', async () => {
  responses['/records'] = { records: [
    row('first', '产能'), row('second', '订单', 'analysis_v2'), row('old', '单点', 'investigation'),
    { ...row('new-record-abC9', '产能', 'investigation'), edition }, row('v', '变化', 'version'), row('r', '周报', 'report'),
  ] }
  await mount(<History refresh={0} />)
  expect(counts()).toEqual(['6', '—', '—'])
  await click('分析')
  expect(links()).toEqual(['/tally/records/first', '/tally/records/second'])
  await search(' 产能 ')
  expect(links()).toEqual(['/tally/records/first'])
  await click('多轮调查')
  await search(' ABC9 ')
  expect(links()).toEqual(['/tally/records/new-record-abC9'])
  await click('报告')
  expect(one('.tg-empty').textContent).toContain('没有匹配')
  await click('清除筛选')
  expect(links()).toHaveLength(6)
  await click('跨版对照')
  expect(links()).toEqual(['/tally/records/v'])
  await click('报告')
  expect(links()).toEqual(['/tally/records/r'])
  expect(paths()).toEqual(['/api/tally/records'])
})

test('ledger counts unknown and expired actions, retaining counts when comparing sealed observations', async () => {
  responses['/records'] = { records: [row('a', '指标')] }
  responses['/actions'] = { actions: ['unknown', 'reserved', 'dispatched', 'failed', 'committed'].map(state =>
    ({ state, kind: 'query', id: state, purpose: 'explore', created_at: at,
      expires_at: state === 'reserved' ? '2001-01-01' : '2100-01-01', result: state === 'committed' ? 'done' : null })) }
  responses['/records?kind=observation&limit=250'] = { records: [
    row('a', '指标'), row('b', '指标'), { ...row('c', '已变更'), updated: true },
  ] }
  responses['/reanalyze'] = { id: 'comparison' }
  const onDone = vi.fn()
  await mount(<History onDone={onDone} refresh={0} />)
  await click('动作账本')
  expect(counts()).toEqual(['1', '5', '2'])
  expect(all('form input[name=reason]')).toHaveLength(2)
  expect(links()).toEqual(['/tally/records/done'])
  for (const text of ['待核对', '已预留', '执行中', '未完成', '已提交']) expect(one('tbody').textContent).toContain(text)
  await click('选择两份观测')
  expect(counts()).toEqual(['1', '5', '2'])
  expect(one('option[value=c]')).toBeNull()
  await change('select[name=base]', 'a')
  await change('select[name=target]', 'a')
  expect(button('核对并比较').disabled).toBe(true)
  await change('select[name=target]', 'b')
  await click('核对并比较')
  expect(posts()[0][1].request).toEqual({ anchor: 'b', reference_id: 'a', options: {} })
  expect(onDone).toHaveBeenCalledWith({ id: 'comparison' })
})

const watch = (id, name, status, handling = 'none') => ({
  id, status, revision: 3, position: 1, next_at: '2100-01-01T00:00:00Z', approved: { unit: '件' },
  rule: { name, measure: 'value', comparison: 'lt', threshold: 20, windows: 7, every_days: 1 },
  windows: [{ id: 'window-' + id, position: 0, attempt: 1, state: 'complete', handling, period,
    record_id: 'ref', decision: { value: '15', unit: '件', triggered: handling !== 'none' } }],
})

test('watch search and status filters preserve the unfiltered latest-window totals without reads', async () => {
  responses['/watches'] = { scheduler: false, watches: [
    watch('1', '生产 A', 'active', 'open'), watch('2', '生产 B', 'paused', 'acknowledged'),
    watch('3', '交付', 'complete', 'resolved'), { id: '4', status: 'stopped', unavailable: true },
  ] }
  await mount(<Watches refresh={0} />)
  expect(counts()).toEqual(['4', '1', '1', '2'])
  expect(container.textContent).toContain('关闭自动调度')
  await search('生产')
  await click('已暂停')
  expect(links()).toEqual(['/tally/watches/2'])
  expect(counts()).toEqual(['4', '1', '1', '2'])
  await search(' a ')
  expect(one('.tg-empty')).toBeTruthy()
  await click('监控中')
  expect(links()).toEqual(['/tally/watches/1'])
  await click('已完成')
  await click('清除筛选')
  expect(links()).toHaveLength(4)
  expect(paths()).toEqual(['/api/tally/watches'])
})

test('monitor and signal confirmations use separate endpoints, reasons and revision semantics', async () => {
  const reload = vi.fn()
  responses['/watches/1'] = watch('1', '车间', 'active', 'open')
  responses['/watches/1/control'] = {}
  responses['/signals/window-1/handle'] = {}
  await mount(<Watches uid="1" reload={reload} />)
  expect(one('article').textContent).toContain('待认领')
  expect(one('progress').value).toBe(1)
  await change('select[name=command]', 'pause')
  await change('form[aria-label=监控操作] input', '手动暂停')
  await act(async () => one('form[aria-label=监控操作] button').click())
  await change('select[name=action]', 'resolved')
  await change('form[aria-label=处理本期信号] input', '已复核')
  await act(async () => one('form[aria-label=处理本期信号] button').click())
  expect(posts()).toEqual([
    ['/api/tally/watches/1/control', { command: 'pause', reason: '手动暂停', revision: 3 }],
    ['/api/tally/signals/window-1/handle', { action: 'resolved', reason: '已复核' }],
  ])
  expect(reload).toHaveBeenCalledTimes(2)
})

test('monitor registration requires a fresh preview after the threshold changes', async () => {
  responses['/watches'] = { watches: [] }
  responses['/watches/preview'] = { windows: 1, first_at: at, last_at: at, total_queries: 2, total_rows_limit: 50, approval_id: 'ok' }
  await mount(<RegisterWatch result={analysis} />)
  expect(request).not.toHaveBeenCalled()
  await change('[name=threshold]', '42')
  await click('预览监控计划')
  expect(posts()[0][1]).toMatchObject({ name: '产能 · 窗口监控', threshold: '42', request: analysis.request })
  expect(button('确认并启用监控')).toBeDefined()
  await change('[name=threshold]', '40')
  expect(button('确认并启用监控')).toBeUndefined()
  expect(posts()).toHaveLength(1)
})

test('inbox includes incoming deliveries in the workspace channel, preserving redaction and correction de-duplication', async () => {
  responses['/deliveries'] = { deliveries: [
    { id: 'one', record_id: 'report-oneXYZ', recipient: 'Alice', outgoing: true, channel: 'inbox', created_at: at,
      updates: 1, replacement: 'report-two' },
    { id: 'two', record_id: 'report-two', recipient: 'Alice', outgoing: true, channel: 'inbox', created_at: at, replaces: 'one' },
    { id: 'three', record_id: 'received', recipient: 'Bob', outgoing: false, channel: 'inbox', created_at: at },
    { id: 'four', record_id: 'export', recipient: 'Bob', channel: 'export', created_at: at },
    { id: 'five', created_at: at, record_id: 'private_record', recipient: 'private_name', unavailable: true },
  ] }
  await mount(<Inbox refresh={0} />)
  expect(container.innerHTML).not.toContain('private_')
  expect(one('tbody').textContent).toContain('不可用')
  await click('工作区交付')
  expect(links()).toHaveLength(3)
  await search('xyz')
  expect(links()).toEqual(['/tally/records/report-oneXYZ'])
  expect(button('交付更正版')).toBeUndefined()
  await search(' bob ')
  expect(links()).toEqual(['/tally/records/received'])
  await click('离线导出')
  expect(links()).toEqual(['/tally/records/export'])
  await search('Alice')
  expect(one('.tg-empty')).toBeTruthy()
  await click('清除筛选')
  expect(links()).toHaveLength(4)
  expect(paths()).toEqual(['/api/tally/deliveries'])
})

test('report summary retains owner and tier gates, and submitting a workspace delivery displays the receipt', async () => {
  const report = { points: ['original'], claims: [{ id: 'a' }], panels: [
    { record_id: 'original', kind: 'analysis', window: period, value: '42', filters: [], checks: [],
      cells: [], tier: 'formal', views: {}, claims: [{ payload: {} }] },
  ] }
  const result = { id: 'r', owned: true, release, tier: 'formal', report }
  responses['/reports/r/deliver'] = { delivery: { channel: 'inbox', id: 'receipt', recipient: 'Alice' } }
  await mount(<Report result={{ ...result, tier: 'withheld' }} enabled />)
  expect(container.textContent).toContain('暂停出具')
  expect(one('form')).toBeNull()
  await mount(<Report result={{ ...result, owned: false }} enabled />)
  expect(one('form')).toBeNull()
  await mount(<Report result={result} enabled />)
  expect(counts()).toEqual(['1', '1', '通过核验', '42件'])
  await change('[name=username]', ' Alice ')
  await click('交付至工作区')
  expect(posts()).toEqual([['/api/tally/reports/r/deliver', { channel: 'inbox', username: 'Alice' }]])
  expect(one('[role=status]').textContent).toContain('回执 receipt')
})

test('issuing a report keeps the anchor first, and withdrawing requires a reason and explicit confirmation', async () => {
  const refresh = vi.fn()
  responses['/reports'] = { id: 'report' }
  responses['/records/base/correct'] = {}
  await mount(<><Issue result={analysis} onDone={vi.fn()} /><Correction result={analysis} refresh={refresh} /></>)
  await click('核验并签发 1 项')
  expect(posts()[0][1].points).toEqual(['base'])
  await change('[name=reason]', '单位已调整')
  await click('确认撤回')
  expect(posts()).toHaveLength(1)
  await act(async () => one('[name=confirm]').click())
  await click('确认撤回')
  expect(posts()[1]).toEqual(['/api/tally/records/base/correct', { replacement: null, operation: null, reason: '单位已调整' }])
  expect(refresh).toHaveBeenCalledOnce()
})

test('workflow picker accepts only current owned analyses, resetting the source start field on reuse', async () => {
  const onChange = vi.fn()
  responses['/records?kind=analysis'] = { records: [row('valid', '指标'), { ...row('old', '过期'), updated: true },
    { ...row('external', '他人'), owned: false }] }
  const task = { action: 'query', request: { release_id: 'rel', period }, start_field: 'original' }
  responses['/records/valid/workflow'] = { graph: { nodes: [{ type: 'tally', data: { config: { task } } }] } }
  await mount(<QueryPicker value={task} onChange={onChange} />)
  expect(all('option').map(el => el.value)).toEqual(['', 'valid'])
  expect(container.textContent).toContain('发布 rel')
  await change('select', 'valid')
  expect(onChange).toHaveBeenCalledWith({ ...task, start_field: null })
})

test('run records distinguish corrected originals and draft creation respects the report option', async () => {
  responses['/records?run_id=run%2F1'] = { records: [row('valid', '指标'), { ...row('old', '旧版'), updated: true }] }
  responses['/records/base/workflow?report=false'] = { name: 'draft', graph: { nodes: [] } }
  responses['/api/workflows'] = { id: 'created' }
  await mount(<><RunRecords runId="run/1" /><SaveWorkflow result={analysis} /></>)
  expect(one('a[href="/tally/records/valid"]').textContent).toContain('已封存')
  expect(one('a[href="/tally/records/old"]').textContent).toContain('更正或撤回')
  await act(async () => one('input[type=checkbox]').click())
  await click('创建草稿并打开画布')
  expect(paths()).toContain('/api/tally/records/base/workflow?report=false')
  expect(posts()).toEqual([['/api/workflows', { name: '产能 · 归因分析', graph: { nodes: [] } }]])
})

test('a read-only probe skips setup requests, explains limited verification and clears stale checks', async () => {
  const path = '/records/abc/probe'
  responses[path] = { id: 'one', focus: { subject: ['A'], limit: '仅线索' }, read_only: true }
  responses[path + '/verify'] = { id: 'one', verified: false, count: 2,
    levels: { decision: { status: 'limited', reason: '缺少方法' } } }
  await mount(<Probe uid="abc" enabled />)
  expect(paths()).toEqual(['/api/tally' + path])
  expect(button('推导预测')).toBeUndefined()
  await click('复核取证')
  expect(one('[role=status]').textContent).toContain('复核范围有限')
  expect(one('[role=status]').textContent).toContain('缺少方法')
  responses[path].id = 'two'
  await click('复核取证')
  expect(one('[role=alert]').textContent).toContain('请重新复核')
  expect(container.textContent).not.toContain('缺少方法')
})

test('a point inquiry invalidates its proposed plan when the query budget changes', async () => {
  const single = { ...release, hypotheses: { outage: { label: '停机' } }, inquiry_scopes: {
    scope: { label: '时段', subject: 'A', authority: '授权', hypothesis: 'outage', start: '2026-01-01', end: at },
  } }
  responses['/investigations/plan'] = { plan_id: 'plan', request: single.inquiry_scopes.scope, queries: 2, coverage: [] }
  await mount(<InquiryDesk releases={[single]} onDone={vi.fn()} />)
  await click('预览取证范围')
  expect(button('批准并取证')).toBeDefined()
  await change('[name=query_budget]', '2')
  expect(button('批准并取证')).toBeUndefined()
  expect(posts()).toHaveLength(1)
})

test('empty history, monitors and deliveries each show an actionable empty state', async () => {
  responses['/records'] = { records: [] }
  responses['/watches'] = { watches: [], scheduler: true }
  responses['/deliveries'] = { deliveries: [] }
  await mount(<><History refresh={0} /><Watches refresh={0} /><Inbox refresh={0} /></>)
  expect(all('.tg-empty a').map(link => link.getAttribute('href'))).toEqual(['/tally', '/tally/history', '/tally/history'])
  expect(one('table')).toBeNull()
})

test('KnowledgeDiff, InvestigationResult, Report and Probe strip restricted paths, payloads and event coordinates', async () => {
  const diffHtml = renderToStaticMarkup(<KnowledgeDiff preview={{
    has_conflicts: true,
    changes: [
      { path: 'rules.private_binding', change_kind: 'conflict', conflict_reason: '与 rules.private_binding 冲突',
        base_value: 'QA_OLD', local_value: 'QA_LOCAL', proposed_value: 'QA_NEW' },
      { path: 'rules.scope', change_kind: 'modified', base_value: { ok: 1, source_pins: { s: 'LEAK_PIN' }, payload: 'LEAK_PAYLOAD', full_partitions: ['LEAK_PART'], events: [{ id: 'e1', coordinate: 'LEAK_COORD' }] }, local_value: null, proposed_value: { ok: 2 } },
    ],
    local_exceptions_preserved: ['rules.private_binding', 'rules.scope'],
    invalidated_record_ids: [], preserved_record_ids: [],
  }} />)
  expect(diffHtml).toContain('rules.[受限字段]')
  expect(diffHtml).toContain('保留本地例外　rules.[受限字段]、rules.scope')
  expect(diffHtml).toContain('受限字段（已脱敏）')
  expect(diffHtml).not.toMatch(/private_binding|QA_OLD|QA_LOCAL|QA_NEW|LEAK_PIN|LEAK_PAYLOAD|LEAK_PART|LEAK_COORD/)

  const inq = {
    id: 'inq1', kind: 'investigation', owned: true, release: { ...release, operations: ['C09'] }, notices: [],
    investigation: {
      assessment: 'supported', proposition: '停机检查', distinct_origins: 1, alternative: '排班', limit: '范围',
      claim_limit: '不证因果', stop: 'checked', gaps: [],
      context: { request: { subject: 'A', known_at: at }, asset: 'M1' },
      support: [{ id: 'e1', asset: 'M1', start: at, end: at, known_at: at, coordinate: 'LEAK_INQ_COORD' }],
      contradict: [],
    },
  }
  const rep = {
    id: 'rep1', kind: 'report', owned: false, release, notices: [],
    report: {
      points: ['p1'], claims: [],
      panels: [{ record_id: 'p1', kind: 'version', tier: 'formal', at, basis: 'b', method: 'm',
        claims: [{ id: 'c1', kind: 'C10', limit: '报告限制', payload: { mode: 'restate', restated: '1', unit: '元', secret: 'LEAK_REP_PAYLOAD' } }] }],
    },
  }
  const combined = renderToStaticMarkup(<MemoryRouter>
    <InvestigationResult result={inq} builder={false} onRefresh={vi.fn()} onDone={vi.fn()} enabled={false} />
    <Report result={rep} enabled={false} />
  </MemoryRouter>)
  expect(combined).not.toMatch(/LEAK_INQ_COORD|LEAK_REP_PAYLOAD/)
  expect(combined).toContain('报告限制')
})
