// node --experimental-strip-types --test frontend/tests/ask-review.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'
import {
  account, available, contextKey, current, decisionBody, executionBody, readPreview, reviewedRequest,
} from '../src/pages/tally/AskReview.ts'

const text = '  🧪甲\n不含乙  不含乙 '
const actor = { verified: true, mode: 'local', role: 'user', groups: ['g'], username: 'person' }
const releases = ['manual', 'learned'].map((release_id, i) => ({
  release_id, name: release_id, learned: i === 1, version: 7, active: true, paused: false,
  uses: ['explore'], calendar: { zone: 'UTC' },
}))
const consent = { provider: 'local', destination: 'synthetic', approved: true }

function fixture(release = releases[0], previous = undefined) {
  const { release_id, learned, version } = release
  const original = { text, release_id, ...(previous ? { previous } : {}), source_ids: ['one', 'two'], consent }
  const segments = [
    { id: 'z', start: 2, end: 4, quote: '🧪甲', use: 'metric', meaning: '合成指标', destination: 'metric' },
    { id: 'b', start: 5, end: 8, quote: '不含乙', use: 'filter', meaning: '排除乙', destination: 'left' },
    { id: 'a', start: 10, end: 13, quote: '不含乙', use: 'filter', meaning: '排除乙', destination: 'right' },
  ]
  const execution = {
    metric: '甲', goal: 'test', period: { start: '2030-01-01', end: '2030-01-02' },
    reference: null, groups: [], filters: ['乙', '乙'], logic: { not: { any: [0, 1] } },
    scope: ['left', 'right'], operations: ['C01'], sources: ['one'], inheritance: { previous: !!previous },
    unit: 'u', population: 'all', windows: { target: {} }, clock: { zone: 'UTC' },
    comparison: null, previous_scope: previous ? { id: previous } : null, path: 'one',
  }
  const preview = {
    schema: 4, text, release_id, learned, version, previous: previous ?? null, zone: 'UTC',
    today: new Date(Date.now()).toISOString().slice(0, 10), segments, execution, summary: ['合成条件'],
  }
  const confirmation = {
    token: 'one-use-only', execution_id: 'whole-id', expires_at: new Date(Date.now() + 120000).toISOString(),
  }
  const request = {
    release_id, question: text, source_ids: ['one'], period: execution.period,
    filters: [], groups: [], reference: null, operations: ['C01'], implementation: 'server-only',
  }
  const accepted = {
    schema: 4, request, reading: {}, routes: [], summary: preview.summary, audit: {},
    preview: structuredClone(preview),
    confirmation: {
      preview_id: 'challenge', event_id: 'decision', actor: 'owner', proposal_hash: 'proposal',
      issued_at: new Date(Date.now() - 2000).toISOString(), confirmed_at: new Date(Date.now() - 100).toISOString(),
      decision: 'accept', segment_ids: segments.map(s => s.id), execution_id: confirmation.execution_id,
    },
    previous: preview.previous, prior: null, manifest: 'manifest', request_hash: 'opaque',
  }
  return { original, first: { preview, confirmation }, accepted }
}

const now = Date.parse('2030-01-01T23:59:00Z')
test.beforeEach(t => { t.mock.method(Date, 'now', () => now) })
const open = ({ original, first }) => readPreview(first, original, releases, now)

test('an identified user and an active explorable definition are required', () => {
  assert.ok(account(actor))
  for (const me of [null, { ...actor, verified: false }, { ...actor, mode: 'off' }, { ...actor, username: ' ' }])
    assert.equal(account(me), '')
  for (const change of [{ username: 'other' }, { groups: [] }, { role: 'builder' }, { mode: 'oidc' },
    { user_can_chat: false }]) assert.notEqual(account(actor), account({ ...actor, ...change }))
  assert.ok(releases.every(available))
  for (const change of [{ active: false }, { paused: true }, { needs_types: true }, { uses: ['report'] }])
    assert.equal(available({ ...releases[0], ...change }), false)
})

test('changing the user, navigation, question, topic, grants or inherited context discards the form', () => {
  const context = {
    releases, scope: ['one'], names: ['first'], previous: 'prior', initial: text, initialRelease: 'manual',
  }
  const key = contextKey(account(actor), 'page', context)
  assert.equal(contextKey(account(actor), 'page', structuredClone(context)), key)
  assert.notEqual(contextKey(account({ ...actor, username: 'other' }), 'page', context), key)
  assert.notEqual(contextKey(account(actor), 'other', context), key)
  for (const change of [
    { scope: ['one', 'two'] }, { names: ['renamed'] }, { previous: 'new' },
    { initial: text.trim() }, { initialRelease: 'learned' },
    { releases: releases.map(r => ({ ...r, version: r.version + 1 })) },
    { releases: releases.map(r => ({ ...r, uses: [] })) },
    { releases: releases.map(r => ({ ...r, calendar: { zone: 'Asia/Shanghai' } })) },
  ]) assert.notEqual(contextKey(account(actor), 'page', { ...context, ...change }), key)
})

for (const release of releases) {
  test(release.name + ' preserves the entire original and sends only the ordered explicit decisions', () => {
    const data = fixture(release, 'previous')
    const original = structuredClone(data.original)
    const pending = open(data)
    assert.equal(pending.stage, 'pending')
    assert.equal(pending.preview.text, text)
    assert.deepEqual(pending.preview.segments.map(s => s.quote), ['🧪甲', '不含乙', '不含乙'])
    const ids = new Set(['a', 'z', 'b'])
    assert.deepEqual(decisionBody(pending, 'accept', ids, true), {
      ...original, confirmation: {
        token: 'one-use-only', decision: 'accept', segment_ids: ['z', 'b', 'a'], execution_id: 'whole-id',
      },
    })
    assert.deepEqual(decisionBody(pending, 'reject', new Set(), false), {
      ...original, confirmation: { token: 'one-use-only', decision: 'reject' },
    })
    assert.deepEqual(data.original, original)
  })
}

test('no missing, extra, invented or model-filled decisions and no implicit overall consent', () => {
  const data = fixture()
  data.first.confirmation.decision = 'accept'
  data.first.preview.segments.forEach(s => { s.checked = true })
  const pending = open(data)
  for (const ids of [[], ['z', 'b'], ['z', 'b', 'b'], ['z', 'b', 'x'], ['a', 'b', 'z', 'x']])
    assert.throws(() => decisionBody(pending, 'accept', new Set(ids), true))
  const all = new Set(['a', 'b', 'z'])
  for (const whole of [undefined, 1, false, 'true'])
    assert.throws(() => decisionBody(pending, 'accept', all, whole))
  assert.throws(() => decisionBody(pending, 'other', all, true))
})

test('numeric segment IDs round-trip without conversion, even with an automatic release choice', () => {
  const data = fixture()
  data.original.release_id = null
  data.first.preview.segments.forEach((s, i) => { s.id = i })
  const pending = open(data)
  const decision = decisionBody(pending, 'accept', new Set([2, 0, 1]), true)
  assert.equal(decision.release_id, null)
  assert.deepEqual(decision.confirmation.segment_ids, [0, 1, 2])
  assert.throws(() => decisionBody(pending, 'accept', new Set(['0', '1', '2']), true))
})

test('structured meaning stays display-only, including in a follow-up', () => {
  const data = fixture(releases[1], 'prior')
  const meaning = { input: 'right', operation: 'exclude', members: ['乙'] }
  data.first.preview.segments[2].meaning = meaning
  data.first.confirmation.expires_at = '2030-01-01T23:59:59.123456+00:00'
  const review = open(data)
  assert.deepEqual(review.preview.segments[2].meaning, meaning)
  const { confirmation, ...original } = decisionBody(review, 'accept', new Set(['a', 'b', 'z']), true)
  assert.deepEqual(original, data.original)
  assert.deepEqual(Object.keys(confirmation).sort(), ['decision', 'execution_id', 'segment_ids', 'token'])
})

test('quote boundaries use code points, preserve negation, spaces and repeated occurrences', () => {
  for (const change of [
    a => { a[0].end++ }, a => { a[0].start = -1 }, a => { a[0].quote = '甲' },
    a => { a[1].quote = '含乙'; a[1].start++ }, a => { a[2].end++ },
    a => { a[2].start = a[1].start; a[2].end = a[1].end },
    a => a.pop(), a => a.reverse(), a => { a[2].id = 'b' }, a => { a[0].id = 0 },
    a => { a[0].use = '' }, a => { a[0].meaning = null }, a => { delete a[0].destination },
  ]) {
    const data = fixture()
    change(data.first.preview.segments)
    assert.throws(() => open(data))
  }
})

test('no one-step request, historical schema, missing execution, or stale definition or context', () => {
  for (const change of [
    f => { f.request = {} }, f => { f.preview.schema = 3 }, f => { f.preview.text = text.trim() },
    f => { f.preview.release_id = 'learned' }, f => { f.preview.version++ },
    f => { f.preview.learned = true }, f => { f.preview.previous = 'other' },
    f => { f.preview.zone = 'Asia/Shanghai' }, f => { delete f.preview.execution.logic },
    f => { delete f.preview.execution.windows }, f => { delete f.preview.execution.clock },
    f => { delete f.preview.execution.previous_scope }, f => { delete f.preview.execution.population },
    f => { f.preview.segments = [] }, f => { f.preview.summary = 'not a list' },
    f => { f.confirmation.token = '' }, f => { delete f.confirmation.execution_id },
    f => { f.confirmation.expires_at = 'invalid' }, f => { f.confirmation.expires_at = '2030-01-02T02:00:00' },
    f => { f.confirmation.expires_at = new Date(now).toISOString() },
  ]) {
    const data = fixture()
    change(data.first)
    assert.throws(() => open(data))
  }
  const { first, original } = fixture()
  assert.throws(() => readPreview(first, original, [], now))
  assert.throws(() => readPreview(first, original, [releases[0], releases[0]], now))
  assert.throws(() => readPreview({ question: '请补充' }, original, releases, now))
})

test('expiry and calendar rollover invalidate pending and planned work', t => {
  const data = fixture()
  const pending = open(data)
  assert.ok(current(pending, now + 59999))
  assert.equal(current(pending, now + 60000), false)
  assert.equal(current({ ...pending, expires: now }, now), false)
  t.mock.method(Date, 'now', () => now + 60000)
  assert.throws(() => open(data))
  assert.throws(() => decisionBody(pending, 'reject', new Set(), false))
  assert.throws(() => decisionBody(pending, 'accept', new Set(['z', 'b', 'a']), true))
  assert.throws(() => reviewedRequest(data.accepted, pending))
  assert.throws(() => executionBody(planned(pending, data.accepted.request)))
})

test('a stale, rejected, incomplete, wrong-scope or differently worded acceptance cannot supply a plan', () => {
  const data = fixture()
  const pending = open(data)
  for (const change of [
    r => { r.schema = 3 }, r => { r.rejected = true }, r => { r.question = '请澄清' },
    r => { delete r.audit }, r => { r.request_hash = '' }, r => { r.previous = 'other' },
    r => { delete r.request }, r => { r.request.release_id = 'learned' }, r => { r.request.question = text.trim() },
    r => { r.request.token = 'copied' }, r => { r.request.preview = {} },
    r => { r.request.source_ids.push('third') }, r => { r.request.source_ids = [] },
    r => { delete r.request.source_ids },
    r => { delete r.confirmation }, r => { r.confirmation = data.first.confirmation },
    r => { r.confirmation.decision = 'reject' }, r => { r.confirmation.token = 'copied' },
    r => { r.confirmation.execution_id = 'other' }, r => { r.confirmation.segment_ids.reverse() },
    r => { r.confirmation.confirmed_at = data.first.confirmation.expires_at },
    r => { r.preview.execution.logic = { all: [0, 1] } }, r => { delete r.preview },
  ]) {
    const response = structuredClone(data.accepted)
    change(response)
    assert.throws(() => reviewedRequest(response, pending))
  }
})

function planned(pending, request) {
  return {
    stage: 'planned', preview: pending.preview, day: pending.day, expires: pending.expires, request, key: 'once',
    plan: { plan_id: 'plan', status: 'ready', selected: 'route', request: { question: 'do not substitute' } },
  }
}

test('plan and execution get the same unedited server request, never the preview or the plan echo', () => {
  for (const r of releases) {
    const data = fixture(r)
    const pending = open(data)
    const request = reviewedRequest(data.accepted, pending)
    assert.equal(request, data.accepted.request)
    const review = planned(pending, request)
    const body = executionBody(review)
    assert.equal(body.request, request)
    assert.deepEqual(body, { request, plan_id: 'plan', key: 'once', allow_partial: false })
    review.plan.status = 'partial'
    assert.equal(executionBody(review).allow_partial, true)
    for (const change of [{ status: 'blocked' }, { status: 'unknown' }, { selected: null }, { plan_id: '' }])
      assert.throws(() => executionBody({ ...review, plan: { ...review.plan, ...change } }))
  }
})
