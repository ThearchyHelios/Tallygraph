import assert from 'node:assert/strict'
import { test } from 'node:test'
import { executionRows, scopeText, termText } from '../src/pages/tally/LearnExecution.ts'

const clause = (field, op, ...values) => ({ field, op, values })
const rule = {
  population: [[clause('pool', 'eq', 'AA')]],
  left: { op: 'count', where: [[clause('state', 'present')]] },
  right: { op: 'sum', field: 'qty', where: [[clause('ok', 'eq', true)]] },
  fact: { table: 'T1', day: 'ts', date_kind: 'instant', keys: ['p', 'i'] },
  roster: { table: 'T2', day: 'day', keys: ['parent', 'item'] }, unit: '%',
}

test('changing prose cannot change the execution displayed to an operator', () => {
  const rows = executionRows(rule)
  assert.deepEqual(executionRows({ ...rule, meaning: 'Only BB', quote: 'BB', label: 'BB' }), rows)
  assert.equal(rows[0][1], '("pool" = "AA")')
  assert.deepEqual(rows.slice(1, 3), [['分子', '计数 · ("state" 非空)'], ['分母', '求和 "qty" · ("ok" = true)']])
  assert.deepEqual(rows.slice(3), [
    ['实收', '"T1" · 时间点 "ts" · 有序键 "p"、"i"'], ['应报', '"T2" · 业务日 "day" · 有序键 "parent"、"item"'],
    ['单位', '"%"'],
  ])
})

test('identical labels do not erase a changed binding, denominator or population', () => {
  const current = { ...rule, meaning: 'same' }
  for (const change of [
    { fact: { ...rule.fact, keys: ['i', 'p'] } }, { roster: null },
    { right: null }, { right: { ...rule.right, where: [] } },
    { population: [[clause('pool', 'eq', 'BB')]] },
  ]) assert.notDeepEqual(executionRows(current), executionRows({ ...current, ...change }))
})

test('scope displays group boundaries, quoted strings, strict bounds and null predicates', () => {
  const a = clause('n', 'ge', 5)
  const b = clause('kind', 'in', ' 5 ', 'x、y')
  const c = clause('t', 'is_null')
  assert.equal(scopeText([[a, b], [c]]), '("n" ≥ 5 且 "kind" 属于 " 5 "、"x、y") 或 ("t" 为空)')
  assert.notEqual(scopeText([[a, b], [c]]), scopeText([[a], [b, c]]))
  assert.notEqual(scopeText([[a]]), scopeText([[clause('n', 'ge', '5')]]))
  assert.notEqual(scopeText([[a]]), scopeText([[clause('n', 'gt', 5)]]))
  assert.notEqual(scopeText([[b]]), scopeText([[clause('kind', 'not_in', ' 5 ', 'x、y')]]))
})

test('missing inputs and unsafe numbers never render as an unrestricted count', () => {
  assert.equal(scopeText([]), '无附加限制')
  assert.match(scopeText(undefined), /待核对/)
  assert.match(scopeText([[]]), /待核对/)
  assert.match(scopeText([[clause('x', 'future', 2)]]), /待核对/)
  assert.match(scopeText([[clause('x', 'eq', 2 ** 53)]]), /精确显示范围/)
  assert.match(termText({ op: 'unknown' }), /待核对/)
})
