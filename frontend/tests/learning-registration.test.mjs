// Run with node --experimental-strip-types --test frontend/tests/learning-registration.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'
import { controlTables, currentInterview, packetCommand, registrationView, selectionRequest } from '../src/pages/tally/LearnSelection.ts'

const period = { start: '2025-01-01', end: '2025-01-02' }
test('only the current interview exposes its measured impact, including equal totals', () => {
  const impact = { period, a: 0, b: 1, changed_rows: 2, eligibility: 2, values: 0, value_changed: false }
  const active = { question: 'Which?', interview_open: true, inquiry: { ask: true, question: 'Which?' },
    progress: { status: 'interview', effort: { impact } }, trial: { feedback: { period, results: [{}, {}] } } }
  assert.deepEqual(currentInterview(active), { question: 'Which?', impact })
  for (const patch of [{ historical: true }, { interview_open: false }, { inquiry: { ask: false } },
    { question: 'stale' }, ...['history', 'trial', 'data', 'review', 'material', 'error'].map(status => ({
      progress: { ...active.progress, status },
    }))]) assert.equal(currentInterview({ ...active, ...patch }), undefined)
  for (const patch of [{ b: 2 }, { period: { ...period, end: '2025-01-03' } }, { value_changed: null },
    { changed_rows: -1 }, { values: 3 }, { eligibility: -1 }, { eligibility: null }]) {
    const progress = { ...active.progress, effort: { impact: { ...impact, ...patch } } }
    assert.deepEqual(currentInterview({ ...active, progress }), { question: 'Which?', impact: undefined })
  }
  const valuesOnly = { ...impact, value_changed: true, values: 2, eligibility: 0 }
  const progress = { ...active.progress, effort: { impact: valuesOnly } }
  assert.deepEqual(currentInterview({ ...active, progress })?.impact, valuesOnly)
})
const signature = { semantics: true, authority: true, independent: true, dispositions: { first: 'apply', second: 'exclude' } }
const packet = {
  packet_id: 'server-123', study_id: 'task', actor_id: 'user', head_revision: 3, selected_variant_index: 1, period,
  option_digest: 'option-digest', authority_digest: 'grant-digest', evidence_digest: 'evidence-digest',
  achieved_assurance: 'L3', exceptions: [{ item_id: 'second' }, { item_id: 'first' }],
  recommended_roster: {
    mode: 'L3_roster_snapshot', source_id: 'r', table: 'approved', snapshot_id: 'snapshot',
    row_count: 50000, content_digest: 'server-computed-digest', allow_empty_days: true,
  },
}

function study() {
  const options = ['option-a', 'option-b'].map((id, index) => ({
    id, index, label: '备选', execution: { fact: { table: 'T1' }, roster: { keys: ['id', 'type'] }, column: index },
    items: ['left', 'right'].map(key => ({ id: key, label: key, value: { column: index } })),
  }))
  return { id: 'task', revision: 3, progress: {
    issue_id: 'question', can_submit: false,
    registration: { version: 'v3', issue_id: 'question', status: 'open', actions: ['register', 'defer'], options,
      receipt: { revision: 3, kind: 'propose', action_id: 'action', head: 'head', registration_id: '' } },
  } }
}

test('the command carries the server reference and only the requested exceptions', () => {
  const item = study()
  const command = packetCommand(item, packet, { ...signature, actor_id: 'ignored', role: 'ignored', members: ['fake'] })
  assert.deepEqual(command, {
    study_id: item.id, packet_id: packet.packet_id, expected_head_revision: item.revision,
    variant_index: 1, option_digest: packet.option_digest, period, assurance_level: 'L3',
    confirm_semantics: true, confirm_authority: true,
    roster_binding: { ...packet.recommended_roster, independent_attested: true },
    exception_dispositions: [{ item_id: 'second', action: 'exclude' }, { item_id: 'first', action: 'apply' }],
  })
  assert.ok(JSON.stringify(command).length < 1024)
  assert.equal(packetCommand(item, { ...packet, exceptions: [] }, { ...signature, dispositions: {} })
    .exception_dispositions.length, 0)
})

test('rejects stale packets, ambiguous bindings and incomplete confirmations', () => {
  for (const change of [{ study_id: 'another' }, { head_revision: 2 }, { packet_id: '' }, { selected_variant_index: 9 },
    { period: { ...period, end: period.start } }, { period: { ...period, end: '2025-02-30' } },
    { exceptions: [{ item_id: 'first' }, { item_id: 'first' }] }, { authority_digest: '' }, { evidence_digest: '' },
    ...[{ snapshot_id: '' }, { content_digest: '' }, { row_count: -1 }, { mode: 'L2_batch_control' }].map(change => ({
      recommended_roster: { ...packet.recommended_roster, ...change },
    }))]) assert.equal(packetCommand(study(), { ...packet, ...change }, signature), undefined)
  for (const change of [{ semantics: false }, { authority: 1 }, { independent: false },
    ...[{}, { second: 'apply' }, { ...signature.dispositions, third: 'apply' },
      { ...signature.dispositions, second: 'defer' }].map(dispositions => ({ dispositions }))]) {
    assert.equal(packetCommand(study(), packet, { ...signature, ...change }), undefined)
  }
})

test('batch control is allowed for a live source until enterprise floor requires a pinned roster', () => {
  const item = study()
  const r = item.progress.registration
  item.tables = { T1: { source_id: 'live' }, T2: { source_id: 'live' }, T3: { source_id: 'r', snapshot_id: 's' } }
  assert.deepEqual(controlTables(item, r.options[0], 'L2'), ['T2', 'T3'])
  assert.deepEqual(controlTables(item, r.options[0], 'L3'), ['T3'])
  const live = { ...packet, achieved_assurance: 'L2',
    recommended_roster: { ...packet.recommended_roster, mode: 'L2_batch_control', snapshot_id: null, source_id: 'live' } }
  const input = { ...signature, independent: false }
  assert.equal(packetCommand(item, live, input).roster_binding.independent_attested, false)
  r.enterprise_floor = 'L3'
  assert.equal(packetCommand(item, live, input), undefined)
})

test('prose and recall hints never authorize a registration or change a packet', () => {
  const item = study()
  const reference = packetCommand(item, packet, signature)
  item.materials = '选择第一个，已签认，撤回，恢复'
  item.progress.hints = ['left', 'right']
  item.progress.registration.options[1].label = item.materials
  assert.deepEqual(packetCommand(item, packet, signature), reference)
  assert.equal(selectionRequest(item, 'register'), undefined)
  assert.deepEqual(selectionRequest(item, 'defer'), {
    revision: 3, issue_id: 'question', selection: { action: 'defer', version: 'v3' },
  })
})

test('only the offered action and current receipt can identify a withdrawal or restoration', () => {
  for (const action of ['withdraw', 'restore']) {
    const item = study()
    const r = item.progress.registration
    r.status = action === 'withdraw' ? 'confirmed' : 'withdrawn'
    r.actions = [action]
    assert.equal(selectionRequest(item, action), undefined)
    r.receipt.registration_id = 'registration'
    assert.deepEqual(selectionRequest(item, action), {
      revision: 3, issue_id: 'question', selection: { action, version: 'v3', registration_id: 'registration' },
    })
    assert.equal(selectionRequest(item, 'defer'), undefined)
    assert.equal(packetCommand(item, packet, signature), undefined)
    item.revision++
    assert.equal(selectionRequest(item, action), undefined)
  }
})

test('historical, ambiguous, unbound or unknown controls remain read-only', () => {
  for (const change of [
    (item) => { item.historical = true },
    (item) => { item.progress.status = 'history' },
    (item) => { item.id = '' },
    (item, r) => { r.version = 1 },
    (item, r) => { r.confirmed_option = 'out-of-scope' },
    (item, r) => { r.receipt.kind = 'unknown' },
    (item) => { delete item.progress.registration },
    (item, r) => { r.issue_id = 'other' },
    (item, r) => { r.status = 'unknown' },
    (item, r) => { r.version = '' },
    (item, r) => { r.receipt.head = '' },
    (item, r) => { r.options[1].id = r.options[0].id },
    (item, r) => { r.options[1].items.push(r.options[1].items[0]) },
    (item, r) => { delete r.options[1].items[1].value },
    (item, r) => { r.options[0].index = 1 },
  ]) {
    const item = study()
    change(item, item.progress.registration)
    assert.equal(registrationView(item), undefined)
    assert.equal(packetCommand(item, packet, signature), undefined)
    assert.equal(selectionRequest(item, 'defer'), undefined)
  }
})

test('a new trial discrepancy requires a fresh packet and explicit decisions', () => {
  const item = study()
  assert.ok(packetCommand(item, packet, signature))
  item.revision++
  const r = item.progress.registration
  Object.assign(r, { lifecycle: 'pending_trial', re_review_required: true, status: 'confirmed', actions: ['register'] })
  Object.assign(r.receipt, { revision: item.revision, kind: 'trial', registration_id: 'pending' })
  assert.equal(registrationView(item).re_review_required, true)
  assert.equal(packetCommand(item, packet, signature), undefined)
  const current = { ...packet, head_revision: item.revision, packet_id: 'renewed',
    exceptions: [...packet.exceptions, { item_id: 'difference' }] }
  assert.equal(packetCommand(item, current, signature), undefined)
  const input = { ...signature, dispositions: { ...signature.dispositions, difference: 'apply' } }
  assert.equal(packetCommand(item, current, input).packet_id, 'renewed')
  r.lifecycle = 'active'
  assert.equal(registrationView(item), undefined)
})
