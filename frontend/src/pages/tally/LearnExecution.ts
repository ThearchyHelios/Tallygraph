import type { Data } from './api'

// The executable projection is already typed by the server. This formatter has
// no access to prose or consent fields and never evaluates a predicate.
const operators: Record<string, string> = {
  eq: '=', ne: '≠', lt: '<', le: '≤', gt: '>', ge: '≥', in: '属于', not_in: '不属于',
  is_null: '为空', present: '非空',
}

function literal(value: unknown) {
  if (typeof value === 'number' && !Number.isSafeInteger(value)) return '数值超出可精确显示范围'
  return JSON.stringify(value)
}

function predicate(test: Data) {
  if (!test || typeof test.field !== 'string' || !Object.hasOwn(operators, test.op)) return '条件待核对'
  const prefix = literal(test.field) + ' ' + operators[test.op]
  if (test.op === 'is_null' || test.op === 'present') return prefix
  if (!Array.isArray(test.values) || !test.values.length) return '条件值待核对'
  return prefix + ' ' + test.values.map(literal).join('、')
}

export function scopeText(expr: Data[][]) {
  if (!Array.isArray(expr)) return '条件结构待核对'
  if (!expr.length) return '无附加限制'
  return expr.map(group => Array.isArray(group) && group.length
    ? '(' + group.map(predicate).join(' 且 ') + ')' : '条件分组待核对').join(' 或 ')
}

export function termText(term: Data) {
  if (term?.op === 'count') return '计数 · ' + scopeText(term.where)
  if (term?.op === 'sum' && typeof term.field === 'string') {
    return '求和 ' + literal(term.field) + ' · ' + scopeText(term.where)
  }
  return '计算项待核对'
}

function side(link: Data) {
  if (!link || !Array.isArray(link.keys)) return '来源待核对'
  const date = link.date_kind === 'instant' ? '时间点' : link.date_kind === 'local_time' ? '本地时间'
    : (!link.date_kind || link.date_kind === 'business_date' ? '业务日' : '日期类型待核对')
  return [literal(link.table), date + ' ' + literal(link.day), '有序键 ' + link.keys.map(literal).join('、')].join(' · ')
}

export function executionRows(rule: Data): [string, string][] {
  const rows: [string, string][] = [['总体', scopeText(rule.population)],
    [rule.right ? '分子' : '计算', termText(rule.left)]]
  if (rule.right) rows.push(['分母', termText(rule.right)])
  if (rule.fact) {
    rows.push(['实收', side(rule.fact)], ['应报', side(rule.roster)])
    if (rule.unit) rows.push(['单位', literal(rule.unit)])
  }
  return rows
}
