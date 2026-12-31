import assert from 'node:assert/strict'
import test from 'node:test'
import { createTallyClient } from '../../../../packages/sdk-ts/src/tally.ts'

const client = createTallyClient(async (path, init) =>
  [path, init?.method ?? 'GET', init?.body && JSON.parse(init.body)])
const root = '/api/tally/v2'
const investigations = root + '/investigations/v4'

test('creates, loads and verifies V4 without changing the historical investigation wire', async () => {
  const body = { key: 'request', release_id: 'version', hypotheses: [], budget: { max_queries: 2 } }
  assert.deepEqual(await client.investigateV4(body), [investigations, 'POST', body])
  assert.deepEqual(await client.getInvestigationV4('id 1'), [investigations + '/id%201', 'GET', undefined])
  assert.deepEqual(await client.verifyInvestigationV4('id 1'), [investigations + '/id%201/verify', 'POST', {}])
  assert.deepEqual(await client.investigate({ anchor: 'old' }, 'plan', 'key'),
    ['/api/tally/investigations', 'POST', { request: { anchor: 'old' }, plan_id: 'plan', key: 'key' }])
})

test('preserves material separation, explicit cutoffs and the operation key', async () => {
  const body = { key: 'update', binding_id: 'B', material_update: {
    update_id: 'e2', kind: 'late_arriving_evidence', base_release_id: 'v', target_release_id: 'v',
    prior_known_at: '2026-02-01T00:00:00Z', new_known_at: '2026-02-02T00:00:00Z',
    preserves_prior_comparison: true, triggers_recomputation: 'hypothesis_update_only', summary: '迟到证据',
  } }
  assert.deepEqual(await client.advanceInvestigationV4('id', body), [investigations + '/id/advance', 'POST', body])
  assert.throws(() => client.advanceInvestigationV4('../id', body))
})

test('previews a draft and submits only the approved digest', async () => {
  const path = root + '/amendments'
  assert.deepEqual(await client.listAmendments(), [path, 'GET', undefined])
  assert.deepEqual(await client.previewAmendmentDiff('p #'), [path + '/p%20%23/preview-diff', 'POST', {}])
  const approval = { diff_digest: 'd'.repeat(64), approved: true, study_id: 'task' }
  assert.deepEqual(await client.submitAmendment('p #', approval), [path + '/p%20%23/submit', 'POST', approval])
  assert.throws(() => client.submitAmendment('..', approval))
})

test('matching sends separate explicit preconditions and keeps a blank match distinct from listing', async () => {
  const path = root + '/mechanisms'
  const template = { name: '机制', preconditions: ['a & b', 'x=y'] }
  assert.deepEqual(await client.registerMechanismTemplate(template), [path, 'POST', template])
  assert.deepEqual(await client.listMechanismTemplates(), [path, 'GET', undefined])
  assert.deepEqual(await client.matchMechanismTemplates('rate', []), [path + '?metric_kind=rate', 'GET', undefined])
  const [url, method] = await client.matchMechanismTemplates('rate', template.preconditions)
  assert.equal(method, 'GET')
  assert.deepEqual(new URL(url, 'https://example.invalid').searchParams.getAll('active_preconditions'), template.preconditions)
})
