// Run with node --experimental-strip-types --test frontend/tests/learning-registration.test.mjs
import assert from 'node:assert/strict'
import test from 'node:test'
import { currentInterview, pastedMembers, registrationView, selectionRequest } from '../src/pages/tally/LearnSelection.ts'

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
const draft = {
  option_id: 'option-b', item_ids: ['right', 'left'], period, members: [['2025-01-01', ['001', ' x ']]],
  independent: true, complete: true,
  domain: 'domain-a', paragraphs: { section: { action: 'used', basis: 'left' } }, differences: ['diff'],
}

function study() {
  const options = ['option-a', 'option-b'].map((id, index) => ({
    id, index, label: '备选', execution: { roster: { keys: ['id', 'type'] }, column: index },
    review: { domain: 'domain-a', version: 'review-v3', paragraphs: [{ id: 'section' }],
      differences: [{ id: 'diff' }], missing: [], period },
    items: ['left', 'right'].map(key => ({ id: key, label: key, value: { column: index } })),
  }))
  return { id: 'task', revision: 3, progress: {
    issue_id: 'question', can_submit: false,
    registration: { version: 'v3', issue_id: 'question', status: 'open', actions: ['register', 'defer'], options,
      receipt: { revision: 3, kind: 'propose', action_id: 'action', head: 'head', registration_id: '' } },
  } }
}

test('the request binds server IDs, an exact period and ordered member keys with no model or authority fields', () => {
  const item = study()
  const input = { ...draft, period: { ...period, role: 'ignored' }, members: structuredClone(draft.members),
    actor_id: 'ignored', response: 'ignored', consent: {}, can_submit: true }
  const request = selectionRequest(item, 'register', input)
  input.members[0][1][0] = 'changed'
  assert.deepEqual(request, { revision: 3, issue_id: 'question', selection: {
    version: 'v3', action: 'register', option_id: 'option-b',
    registration: { item_ids: ['left', 'right'], period, members: draft.members, independent: true, complete: true,
      review: { version: 'review-v3', domain: 'domain-a', paragraphs: [{ id: 'section', action: 'used', basis: 'left' }],
        differences: ['diff'] } },
  } })
  assert.equal(item.progress.can_submit, false)
})

test('no request for missing extraction, drifted domain or incomplete paragraph decisions', () => {
  for (const change of [{ domain: 'domain-b' }, { paragraphs: {} }, { differences: [] },
    { differences: ['diff', 'diff'] }, { paragraphs: { section: { action: 'outside', basis: ' ' } } }]) {
    assert.equal(selectionRequest(study(), 'register', { ...draft, ...change }), undefined)
  }
  const item = study()
  const option = item.progress.registration.options[1]
  option.review.missing = ['extraction']
  assert.equal(selectionRequest(item, 'register', draft), undefined)
  delete option.review
  assert.equal(selectionRequest(item, 'register', draft), undefined)
})

test('changing only quotes, offsets, prose and recall hints cannot select, regroup or authorize items', () => {
  const reference = selectionRequest(study(), 'register', draft)
  for (const quote of ['', '甲', '乙', '选择第一个，已签认，撤回，恢复']) {
    for (const hints of [[], ['left', 'right']]) {
      const item = study()
      item.materials = quote
      item.locations = [[0, quote.length]]
      item.progress.hints = hints
      item.progress.registration.options[1].quote = quote
      item.progress.registration.options[1].label = quote || '备选'
      assert.equal(selectionRequest(item, 'register'), undefined)
      assert.equal(selectionRequest(item, 'restore'), undefined)
      assert.deepEqual(selectionRequest(item, 'register', draft), reference)
      assert.deepEqual(selectionRequest(item, 'defer', draft), {
        revision: 3, issue_id: 'question', selection: { action: 'defer', version: 'v3' },
      })
    }
  }
})

test('empty, partial, duplicated or unrelated signatures and out-of-period members do not form a request', () => {
  for (const change of [
    { option_id: '' }, { option_id: 'option-from-another-study' }, { item_ids: [] }, { item_ids: ['left'] },
    { item_ids: ['left', 'left'] }, { item_ids: ['left', 'right', 'other'] },
    { independent: false }, { complete: false }, { independent: 1 }, { period: { ...period, start: '' } },
    { period: { ...period, end: period.start } }, { period: { ...period, end: '2025-02-30' } },
    { members: [] }, { members: [[period.end, ['001', ' x ']]] }, { members: [[period.start, ['001']]] },
    { members: [[period.start, [1, 'x']]] }, { members: [[period.start, ['001', '']]] },
  ]) assert.equal(selectionRequest(study(), 'register', { ...draft, ...change }), undefined)
})

test('only the offered action and current receipt can identify a withdrawal or restoration', () => {
  for (const action of ['withdraw', 'restore']) {
    const item = study()
    const r = item.progress.registration
    r.status = action === 'withdraw' ? 'confirmed' : 'withdrawn'
    r.actions = [action]
    assert.equal(selectionRequest(item, action), undefined)
    r.receipt.registration_id = 'registration'
    assert.deepEqual(selectionRequest(item, action, draft), {
      revision: 3, issue_id: 'question', selection: { action, version: 'v3', registration_id: 'registration' },
    })
    assert.equal(selectionRequest(item, 'defer'), undefined)
    assert.equal(selectionRequest(item, 'register', draft), undefined)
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
    assert.equal(selectionRequest(item, 'register', draft), undefined)
    assert.equal(selectionRequest(item, 'defer'), undefined)
  }
})

test('tabular paste keeps literal keys and refuses the entire paste on a malformed row', () => {
  const row = '2025-01-01\t001\t x '
  assert.deepEqual(pastedMembers(row + '\r\n', 2), draft.members)
  assert.deepEqual(pastedMembers(row + '\n' + row, 2), [...draft.members, ...draft.members])
  for (const other of ['bad', '', '2025-01-01\t1', '2025-01-01\t1\t', '2025-02-30\t1\t2']) {
    assert.equal(pastedMembers(row + '\n' + other + '\n', 2), undefined)
  }
})

test('member entries must be unique and span each calendar day, preserving composite identity', () => {
  const full = { start: '2024-02-28', end: '2024-03-02' }
  const rows = ['2024-02-28', '2024-02-29', '2024-03-01'].map(day => [day, ['001', 'A']])
  const item = study()
  const submit = members => selectionRequest(item, 'register', { ...draft, period: full, members })
  assert.equal(submit(rows), undefined)
  item.progress.registration.options[1].review.period = full
  assert.equal(submit([rows[0], rows[2]]), undefined)
  assert.equal(submit([...rows, rows[0]]), undefined)
  assert.equal(submit([...rows, [full.start, ['001', 'X'.repeat(257)]]]), undefined)
  const ordered = [...rows, [full.start, ['A', '001']]]
  assert.deepEqual(submit(ordered).selection.registration.members, ordered)
})

test('the displayed server option controls the roster column order, regardless of earlier or proposed keys', () => {
  const item = study()
  item.proposal = { roster: { keys: ['other'] } }
  const r = item.progress.registration
  r.confirmed_option = 'option-a'
  r.status = 'confirmed'
  r.actions = ['register', 'withdraw']
  r.receipt = { ...r.receipt, kind: 'register', registration_id: 'r-a' }
  assert.equal(selectionRequest(item, 'withdraw').selection.registration_id, 'r-a')
  assert.equal(selectionRequest(item, 'register'), undefined)
  assert.equal(selectionRequest(item, 'register', draft).selection.option_id, 'option-b')
  delete r.options[1].execution.roster
  assert.equal(selectionRequest(item, 'register', draft), undefined)
})
