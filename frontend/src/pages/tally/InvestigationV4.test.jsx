import { expect, test } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { InvestigationDeskV4, InvestigationV4, KnowledgeDiff } from './InvestigationV4'

const at = '2026-01-02T00:00:00Z'
const proof = {
  proof_id: 'proof-A', known_at: at, obligation_proven: true, visibility_proven: true,
  closed_watermark_proven: true, detection_capability_proven: true, absent_refutation_allowed: true,
  gaps: [], source_id: 'private_source', statement_digest: 'private_statement',
}
const plan = {
  plan_revision: 3, subject: '对象甲', window_start: '2026-01-01T00:00:00Z', window_end: at, known_at: at,
  budget: { max_rounds: 5, max_queries: 6 }, consumed: { rounds_used: 2, queries_used: 2, rows_read: 8, model_calls_used: 1 },
  hypotheses: ['refuted', 'supported', 'unobserved', 'conflicted'].map((direction, i) => ({
    hypothesis_id: String(i), label: '候选' + i, proposition: '核对发生窗口', status: direction,
    predictions: [{ direction, prediction_id: '预测' + i, target_role: '信号', expected_outcome: 'present',
      distinct_independent_origins: i === 1 ? 1 : 0, support_refs: ['x', 'y'], refute_refs: ['z'] }],
  })),
  steps: [{ round_number: 1, target_hypothesis_ids: ['0'], action_kind: 'log_probe', probe_result_id: 'probe',
    discriminating_prediction_ids: ['预测0'] }],
  probes: [{ probe_id: 'probe', events: [{ coordinate: 'private_event' }], support_count: 0, refute_count: 0,
    coverage_proof: proof, elapsed_exposure_only_notice: '只记录暴露时长', overlap_minutes: '15/2' }],
  redirects: [{ redirect_id: 'pivot', at_round: 1, from_hypothesis_id: '0', to_hypothesis_id: '1',
    trigger_prediction_id: '预测0', trigger_evidence_direction: 'refuted', trigger_coverage_proof_id: 'proof-A',
    trigger_evidence_refs: ['citation-A'], reason: '闭合后未观察到预期事件' }],
  causal_boundary: { disclosure: '不估算因果份额' }, unknown_alternatives_notice: '保留其他未知机制',
  material_updates: [], claim_pauses: [], amendment_proposals: [],
}
const view = (changes = {}, builder = false) => renderToStaticMarkup(
  <InvestigationV4 record={{ id: 'rec', notices: [], investigation: { ...plan, ...changes } }} builder={builder} />)

test('shows each prediction, independent origins and the auditable pivot without raw event coordinates', () => {
  const html = view()
  for (const item of ['未观测', '有支持', '有反证', '证据冲突', '独立来源 1', '第 1 轮改向', '候选0', '候选1',
    '闭合后未观察到预期事件', '预测0', 'proof-A', 'citation-A', '离线复核', '只记录暴露时长', '15/2 分钟',
    '保留其他未知机制', '不估算因果份额', '登记义务', '可见范围', '闭合水位', '检测能力', '四项条件已满足'])
    expect(html).toContain(item)
  expect(html).not.toContain('private_')
  expect(html).not.toContain('核验下一轮')
})

test('an open condition and truncation are disclosed without an absence refutation', () => {
  const html = view({ probes: [{ ...plan.probes[0], coverage_proof: {
    ...proof, truncated: true, closed_watermark_proven: false, absent_refutation_allowed: false, gaps: ['水位尚未闭合'],
  } }], redirects: [] }, true)
  for (const message of ['水位尚未闭合', '读取已截断', '未见事件不能作为反证', '尚未改向', '核验下一轮', '重查预测', '复核迟到证据'])
    expect(html).toContain(message)
  expect(html).not.toContain('四项条件已满足')
})

test('pauses only named records, keeps exceptions and prevents advance or submission without review', () => {
  const html = view({ claim_pauses: [{
    pause_id: 'pause', defect_hypothesis_id: '1', reason: '待复核', affected_record_ids: ['affected'], preserved_record_ids: ['kept'],
  }], amendment_proposals: [{ proposal_id: 'draft', pause_id: 'pause', proposed_patch: { secret: 'private_column' } }],
  material_updates: [{ kind: 'late_arriving_evidence', preserves_prior_comparison: true }] }, true)
  for (const item of ['声明已暂停', 'affected', 'kept', '预览三方差异', '保留原数学比较']) expect(html).toContain(item)
  for (const item of ['核验下一轮', '提交建模复核', 'private_column']) expect(html).not.toContain(item)
  const diff = renderToStaticMarkup(<KnowledgeDiff preview={{
    has_conflicts: true, changes: [{ path: '范围', change_kind: 'conflict', base_value: '旧规则', local_value: '本地例外',
      proposed_value: '建议规则', conflict_reason: '同时修改' }], local_exceptions_preserved: ['独立例外'],
    invalidated_record_ids: ['affected'], preserved_record_ids: ['kept'],
  }} />)
  for (const message of ['存在冲突', '同时修改', '旧规则', '本地例外', '建议规则', '独立例外', '失效原件', 'affected', '保留原件', 'kept'])
    expect(diff).toContain(message)
})

test('a no-op amendment shows the continuing hold separately from usable records', () => {
  const html = renderToStaticMarkup(<KnowledgeDiff paused={['held']} preview={{
    has_conflicts: false, changes: [], local_exceptions_preserved: [],
    invalidated_record_ids: [], preserved_record_ids: ['usable'],
  }} />)
  expect(html).toContain('仍暂停的原件 · 1')
  expect(html).toContain('失效原件 · 0')
  expect(html).toContain('保留原件 · 1')
  expect(html).toContain('held')
  expect(html).toContain('usable')
})

test('only a builder with an authorized active release sees physical setup controls', () => {
  const desk = builder => renderToStaticMarkup(<MemoryRouter><InvestigationDeskV4 catalog={{ builder, releases: [
    { active: true, name: '可调查', release_id: 'a', uses: ['investigation'], operations: ['C09'] },
    { active: true, name: '未授权', release_id: 'b', uses: ['explore'], operations: ['C01'] },
  ] }} /></MemoryRouter>)
  expect(desk(true)).toContain('可调查')
  expect(desk(true)).not.toContain('未授权')
  expect(desk(false)).not.toContain('只读日志')
  expect(desk(false)).toContain('匹配机制模板')
})
