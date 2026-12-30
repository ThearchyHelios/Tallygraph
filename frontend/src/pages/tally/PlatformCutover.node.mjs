// Run with node --experimental-strip-types --test PlatformCutover.node.mjs
import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import { createTallyClient, distinctExchangeLosses } from '../../../../packages/sdk-ts/src/tally.ts'

const client = createTallyClient(async (path, init) =>
  [path, init?.method ?? 'GET', init?.body && JSON.parse(init.body)])
const root = '/api/tally/v2/'
const scope = { tenant_id: 'TenantA', space_id: 'Workspace' }
const route = { ...scope, object_id: 'objectA', purpose: 'query' }
const exchange = { ...scope, format: 'dbt_metricflow_v1', exchange_id: 'exchangeA' }
const check = async (result, path, body) =>
  assert.deepEqual(await result, [root + path, body ? 'POST' : 'GET', body])

test('encodes filters separately on every scoped index and leaves an omitted filter absent', async () => {
  const filters = { tenant_id: 'Case&A', space_id: 'alpha=2' }
  for (const [method, path] of [
    [client.listCutoverRoutes, 'platform/cutover'], [client.listTenantPolicies, 'platform/tenants/policies'],
    [client.listExchangeRecords, 'exchange/records'], [client.listBlindReceipts, 'blind-acceptance/receipts'],
  ]) {
    await check(method(), path)
    await check(method(filters), path + '?tenant_id=Case%26A&space_id=alpha%3D2')
    await check(method({ space_id: 'Only' }), path + '?space_id=Only')
  }
  await check(client.listPlatformAudit({ ...filters, limit: 25 }),
    'platform/audit?tenant_id=Case%26A&space_id=alpha%3D2&limit=25')
})

test('routes explicit surfaces, filters and rollback revision without changing the source entry', async () => {
  const entry = { ...route, writer_authority: 'tsm2', release_id: 'v1', enabled_surfaces: ['gateway_mcp_a2a'] }
  const resolution = { ...route, surface: 'gateway_mcp_a2a', unmapped_filters: ['unmapped'] }
  const rollback = { ...route, entry_id: 'entryA', expected_revision: 3 }
  await check(client.setCutoverRoute(entry), 'platform/cutover', entry)
  await check(client.resolveCutoverRoute(resolution), 'platform/cutover/resolve', resolution)
  await check(client.rollbackCutoverRoute(rollback), 'platform/cutover/rollback', rollback)
})

test('retains zero quota, metering, request digest and explicit cancellation scope', async () => {
  const policy = { ...scope, max_model_calls_per_day: 0, allowed_actor_ids: ['actor'] }
  const quota = { ...scope, source_ids: ['src'], requested_rows: 5, requested_model_calls: 0 }
  const job = { ...quota, kind: 'analysis', idempotency_key: 'once', request_digest: 'f'.repeat(64) }
  const stop = { ...scope, reason: 'stop' }
  await check(client.upsertTenantPolicy(policy), 'platform/tenants/policies', policy)
  await check(client.checkTenantQuota(quota), 'platform/tenants/quota-check', quota)
  await check(client.reservePlatformJob(job), 'platform/jobs/reserve', job)
  await check(client.cancelPlatformJob('job #1', stop), 'platform/jobs/job%20%231/cancel', stop)
  assert.throws(() => client.cancelPlatformJob('../id', stop))
})

test('the application transport preserves signed exchange metadata only for import and export', async t => {
  // Load the browser client through the same aliases as the application.
  const server = await createServer({
    root: fileURLToPath(new URL('../../../', import.meta.url)),
    server: { middlewareMode: true, watch: null, hmr: false },
    optimizeDeps: { noDiscovery: true },
  })
  t.after(() => server.close())
  const { investigations } = await server.ssrLoadModule('/src/pages/tally/api.ts')
  const meta = { for_model: 'signed value', label: 'visible' }
  const envelope = { ...exchange, payload: { meta }, auto_published: false }
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal('preserveRawJson' in init, false)
    if (url === root + 'exchange/verify') {
      assert.deepEqual(JSON.parse(init.body), { envelope })
      return Response.json({ verified: true, meta })
    }
    if (url === root + 'exchange/export' || url === root + 'exchange/import') return Response.json(envelope)
    return Response.json({ meta })
  })
  for (const result of [
    await investigations.importSemanticExchange({ ...exchange, payload: { meta } }),
    await investigations.exportSemanticExchange({ ...exchange, definition: { meta } }),
  ]) {
    assert.deepEqual(result, envelope)
    assert.deepEqual(await investigations.verifySemanticExchange({ envelope: result }),
      { verified: true, meta: { label: 'visible' } })
  }
  assert.deepEqual(await investigations.listExchangeRecords(), { meta: { label: 'visible' } })
  assert.deepEqual(await investigations.listCutoverRoutes(), { meta: { label: 'visible' } })
})

test('keeps exchanged documents verbatim and distinguishes inline verification from stored verification', async () => {
  const definition = { ' key ': ' raw ', key: 'value' }
  const exported = { ...exchange, definition }
  const imported = { ...exchange, payload: definition }
  const envelope = { ...imported, auto_published: false, losses: [] }
  await check(client.exportSemanticExchange(exported), 'exchange/export', exported)
  await check(client.importSemanticExchange(imported), 'exchange/import', imported)
  await check(client.verifySemanticExchange({ envelope }), 'exchange/verify', { envelope })
  await check(client.verifySemanticExchange('exchangeA'), 'exchange/verify', { exchange_id: 'exchangeA' })
})

test('binds both manifest seals to the receipt and escapes only the receipt path segment', async () => {
  const before = { git_commit: 'a'.repeat(40), core_roots: ['backend/app/tally'] }
  const body = { spec: scope, manifest_before: { ...before, captured_at: 'earlier' },
    manifest_after: { ...before, captured_at: 'later' }, receipt: { accepted: false } }
  await check(client.snapshotFrozenCore(before), 'blind-acceptance/snapshot', before)
  await check(client.saveBlindReceipt(body), 'blind-acceptance/receipts', body)
  await check(client.verifyBlindReceipt('blind #1'), 'blind-acceptance/receipts/blind%20%231/verify', {})
  assert.throws(() => client.verifyBlindReceipt('..'))
})

test('actionKey falls back cleanly when crypto.randomUUID is unavailable in non-secure HTTP contexts', async t => {
  const server = await createServer({
    root: fileURLToPath(new URL('../../../', import.meta.url)),
    server: { middlewareMode: true, watch: null, hmr: false },
    optimizeDeps: { noDiscovery: true },
  })
  t.after(() => server.close())
  const { actionKey } = await server.ssrLoadModule('/src/pages/tally/api.ts')
  const origDesc = Object.getOwnPropertyDescriptor(globalThis, 'crypto')
  t.after(() => {
    if (origDesc) Object.defineProperty(globalThis, 'crypto', origDesc)
  })
  const uuidV4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
  assert.match(actionKey(), uuidV4)
  Object.defineProperty(globalThis, 'crypto', {
    configurable: true,
    value: { getRandomValues: globalThis.crypto.getRandomValues.bind(globalThis.crypto) },
  })
  const lanKey1 = actionKey()
  const lanKey2 = actionKey()
  assert.match(lanKey1, uuidV4)
  assert.match(lanKey2, uuidV4)
  assert.notEqual(lanKey1, lanKey2)
  Object.defineProperty(globalThis, 'crypto', { configurable: true, value: undefined })
  assert.match(actionKey(), /^tg-[a-z0-9]+-[a-z0-9]+-[a-z0-9]+$/)
})

test('deduplicates disclosures only within an identical feature, severity, reason and element', () => {
  const scoped = { element_path: 'alpha', feature: 'criterion', severity: 'scoped', reason: '范围有限', affected_operations: ['C01'] }
  const losses = [scoped, { ...scoped, affected_operations: ['C04', 'C01'] }, { ...scoped, severity: 'blocking' },
    { ...scoped, element_path: 'beta' }, { ...scoped, reason: '仅适用于当前范围' }, { ...scoped, feature: 'filter' }]
  const original = structuredClone(losses)
  const result = distinctExchangeLosses(losses)
  assert.equal(result.length, 5)
  assert.deepEqual(result[0].affected_operations, ['C01', 'C04'])
  assert.deepEqual(result.slice(1), losses.slice(2))
  assert.deepEqual(losses, original)
})
