// Run with node --experimental-strip-types --test CompositeDiscovery.node.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import { createTallyClient } from '../../../../packages/sdk-ts/src/tally.ts'

const client = createTallyClient(async (path, init) => {
  assert.equal(init.method, 'POST')
  return [path, JSON.parse(init.body)]
})
const request = {
  release_id: 'total', period: { start: '2026-02-02', end: '2026-02-03' },
  reference_period: { start: '2026-02-01', end: '2026-02-02' },
  display: { limit: 1, include_hidden_summary: false }, as_of: '2026-02-05T00:00:00Z',
}
const options = { goal: { goal: 'multi_dim_discover', comparing: true, groups: ['shop', 'city'] },
  reuse_record_ids: ['prior'] }

test('previews goal and reuse coordinates without an execution key', async () => {
  const body = { request, ...options }
  assert.deepEqual(await client.planAnalysis(body), ['/api/tally/v2/plan-analysis', body])
})

test('sends a global search budget separately from the display mask', async () => {
  const body = { request, ...options, plan_id: 'preview', key: 'key',
    search: { max_candidates: 12, limit: 6 }, cancellation_budget: 2 }
  assert.deepEqual(await client.discover(body), ['/api/tally/v2/discover', body])
})

test('retains goal-aware and historical execution payloads and encodes replay IDs', async () => {
  const body = { request, plan_id: 'preview', key: 'key' }
  assert.deepEqual(await client.executeV2(request, 'preview', 'key', options),
    ['/api/tally/v2/execute', { ...options, ...body }])
  assert.deepEqual(await client.executeV2(request, 'preview', 'key'), ['/api/tally/v2/execute', body])
  assert.deepEqual(await client.verifyV2('rec 1'), ['/api/tally/v2/records/rec%201/verify', {}])
})

test('preserves incomplete hybrid root watermarks on a discovery receipt', async () => {
  const response = { watermark_closure: { parent_has_local_facts: true, parent_local_watermark: null,
    parent_local_achieved_level: 'L2', common_watermark: null, incomplete_watermarks: ['total'] } }
  assert.deepEqual(await createTallyClient(async () => response).discover({ request, key: 'key' }), response)
})
