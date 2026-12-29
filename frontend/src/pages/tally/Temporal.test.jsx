import { expect, test } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { createTallyClient } from '@agentlab/sdk'
import { QueryForm } from './QueryForm'
import { Review } from './LearnRegistration'
import { packetCommand } from './LearnSelection'
import { GraphResult, HiddenNet, RestatementPanel, TrustBadge } from './Temporal'

const period = { start: '2026-01-01', end: '2026-01-03' }
const request = {
  original_release_id: 'old', current_release_id: 'new', period,
  as_of_before: '2026-01-03T12:00:00Z', as_of_after: '2026-01-05T12:00:00Z', mode: 'symmetric',
}
const attribution = { ...request, method: 'bitemporal.symmetric/1', status: 'verified', unit: '元',
  original_reported: '20', current_restated: '24', total_delta: '4', data_revision_delta: '-1/2',
  qualification_and_rule_delta: '9/2', uncertain_items: [] }

test('discloses both signed adjustments and never substitutes zero when evidence is missing', () => {
  const panel = renderToStaticMarkup(<RestatementPanel value={attribution} />)
  for (const text of ['数据修订差额', '规则与资格变更差额', '−0.5元', '+4.5元', '两种顺序等权平均']) expect(panel).toContain(text)
  const gap = renderToStaticMarkup(<RestatementPanel value={{ ...attribution, status: 'insufficient_evidence',
    uncertain_items: ['原报时点缺少资料'] }} />)
  expect(gap).toContain('证据不足')
  expect(gap).toContain('原报时点缺少资料')
  expect(gap).not.toContain('差额')
})

test('trust and masked summaries display signed zero, never hidden member details', () => {
  for (const level of ['L1', 'L2', 'L3']) expect(renderToStaticMarkup(<TrustBadge label={level} />)).toContain(level)
  expect(renderToStaticMarkup(<HiddenNet value="0" count={2} unit="元" />)).toContain('0元')
  const panel = renderToStaticMarkup(<HiddenNet value={{ masked_members: 3, contribution_pp: '1/2', operands: { secret: '500' } }} />)
  expect(panel).toContain('3 个')
  expect(panel).toContain('+0.5个百分点')
  expect(panel).not.toContain('secret')
  expect(renderToStaticMarkup(<HiddenNet value={null} />)).toBe('')
})

const item = { id: 'study', revision: 3, progress: { registration: {
  issue_id: 'issue', version: 'v', status: 'open', actions: ['register'], options: [{
    id: 'one', index: 0, label: '对照', execution: { fact: { fact_id: 'sales' }, extra_facts: [{ fact_id: 'plan' }] }, items: [],
  }],
} } }
const batch = { mode: 'L2_batch_control', source_id: 'daily', table: 'days', snapshot_id: null, row_count: 2,
  content_digest: 'digest', allow_empty_days: true, independent_attested: false }
const roster = { ...batch, mode: 'L3_roster_snapshot', table: 'roster', source_id: 'independent', snapshot_id: 'fixed' }
const packet = { study_id: item.id, head_revision: 3, selected_variant_index: 0, period, packet_id: 'packet',
  actor_id: 'actor', authority_digest: 'authority', evidence_digest: 'evidence', option_digest: 'option',
  semantic_projection: { combined_digest: 'sealed' }, fact_controls: { sales: batch, plan: roster },
  achieved_assurance: 'L2', recommended_roster: batch, exceptions: [], as_of: request.as_of_after,
  contrasts: [{ contrast_id: 'edge', summary: '角色 current · 期末', variant_values: { 未匹配: '2' },
    affected_row_count: 2, sample_witnesses: [] }] }
const signature = { independent: true, semantics: true, authority: true, dispositions: {} }

test('each fact needs a control, and every roster needs an explicit attestation even at aggregate L2', () => {
  const command = packetCommand(item, packet, signature)
  expect(command.fact_controls.sales.independent_attested).toBe(false)
  expect(command.fact_controls.plan.independent_attested).toBe(true)
  expect(packetCommand(item, packet, { ...signature, independent: false })).toBeUndefined()
  for (const fact_controls of [undefined, { sales: batch }, { ...packet.fact_controls, third: roster }])
    expect(packetCommand(item, { ...packet, fact_controls }, signature)).toBeUndefined()
  const panel = renderToStaticMarkup(<Review item={item} packet={packet} />)
  for (const text of ['角色 current', '期末', '各事实核对依据', 'roster', 'days', '知识时点']) expect(panel).toContain(text)
})

test('a conflict displays the witness but offers no registration action', () => {
  const conflict = { ...packet, rule_conflicts: [{ left_layer_id: 'a', right_layer_id: 'b', target_scope: 'left',
    proof_status: 'counterexample_proved', witness_description: '两层的资格判断相反', overlap_window: period }] }
  const panel = renderToStaticMarkup(<Review item={item} packet={conflict} />)
  expect(panel).toContain('两层的资格判断相反')
  expect(panel).not.toContain('登记并重新试算')
  expect(packetCommand(item, conflict, signature)).toBeUndefined()
})

test('the SDK sends signed controls and temporal coordinates unchanged', async () => {
  const client = createTallyClient(async (path, init) => [path, JSON.parse(init.body)])
  expect(await client.restateBitemporal(request)).toEqual(['/api/tally/v2/restate', request])
  const options = { period, as_of: request.as_of_before }
  expect(await client.trial('x y', 7, 'key', options)).toEqual(['/api/tally/learning/x%20y/trial',
    { ...options, revision: 7, request_id: 'key' }])
  expect((await client.executeV2({ ...options, release_id: 'new' }, 'plan', 'key'))[1].request.as_of).toBe(options.as_of)
  const command = packetCommand(item, packet, signature)
  expect((await client.registerV2(command))[1].fact_controls).toEqual(command.fact_controls)
})

test('grouped formula analysis shows only the masked member rows and server-supplied net', () => {
  const drilldown = { unit: '个百分点', rows: [{ members: ['东部'], net: '9' }], hidden_net: '-3', hidden_count: 1 }
  const analysis = { views: { C07: { drilldown } }, edition: 'tae.graph/2.2.0' }
  const value = { analysis, parent_total: '1/2', assurance: { achieved_level: 'L3', claim_limits: [] },
    displayed_rows: drilldown.rows, hidden_net: '-3', full_partitions: [{ members: ['private_group'] }] }
  const panel = renderToStaticMarkup(<GraphResult value={value} />)
  expect(panel).toContain('东部')
  expect(panel).toContain('−3个百分点')
  expect(panel).toContain('按分组查看公式贡献')
  expect(panel).not.toContain('private_group')
})
test('a temporal catalog entry exposes both the query and same-release restatement controls', () => {
  const release = {
    active: true, uses: ['explore', 'restate'], operations: ['C01', 'C02', 'C04', 'C10'],
    release_id: 'current', version: 2, name: '核算指标', dimensions: { current: { label: '期末部门' } },
    calendar: { zone: 'UTC', cutoff: '00:00:00', closed_through: '2026-01-02' },
    measures: {}, formulas: {}, paths: [], supports_as_of: true, trust_label: 'L2',
  }
  const page = renderToStaticMarkup(<QueryForm releases={[release]} />)
  for (const text of ['按知识时点查询', 'datetime-local', '双时间重述', '查看查询计划', '期末部门']) expect(page).toContain(text)
})