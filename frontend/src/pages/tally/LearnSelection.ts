import type { Data, Period } from './api'

export type Member = [string, string[]]
export type Option = {
  id: string
  index: number
  label: string
  execution: Data
  items: { id: string; label: string; value: unknown }[]
  review?: {
    version: string; domain: string; period?: Period; missing: string[]
    paragraphs: { id: string; source: string; text: string }[]
    differences: { id: string; path: string; first: unknown; second: unknown }[]
    fields: string[]
    groups: { field: string; kind: string; value: unknown; side: string; disposition: string; count: number }[]
  }
}
export type Registration = {
  issue_id: string
  version: string
  status: 'open' | 'confirmed' | 'withdrawn' | 'deferred'
  options: Option[]
  actions: string[]
  receipt?: { action_id: string; revision: number; kind: string; head: string; registration_id: string } | null
  period?: Period | null
  confirmed_option?: string | null
}
export type Signature = {
  option_id: string
  item_ids: string[]
  period: Period
  members: Member[]
  independent: boolean
  complete: boolean
  paragraphs?: Record<string, { action: string; basis: string }>
  differences?: string[]
  domain?: string
}

const id = (value: unknown): value is string => typeof value === 'string' && !!value.trim()
const distinct = (ids: unknown[]) => new Set(ids).size === ids.length
const date = (s: unknown): s is string => id(s) && s.length === 10 && Number.isFinite(Date.parse(s)) &&
  new Date(s).toISOString().slice(0, 10) === s
const interval = (p?: Period | null) => date(p?.start) && date(p?.end) && p.start < p.end

export const historical = (item: Data) => !!item.historical || item.progress?.status === 'history'

// Only the current interview may show a prompt. A proposal and a trial can
// retain earlier questions for replay even after the operator deferred one.
export function currentInterview(item: Data) {
  const report = item.inquiry
  if (historical(item) || item.progress?.status !== 'interview' || item.interview_open !== true ||
      report?.ask !== true || !id(item.question) || item.question !== report.question) return
  const effect = item.progress.effort?.impact
  const window = item.trial?.feedback?.period
  const points = item.trial?.feedback?.results
  const measured = interval(effect?.period) && window?.start === effect.period.start && window?.end === effect.period.end &&
    Array.isArray(points) && Number.isSafeInteger(effect.a) && Number.isSafeInteger(effect.b) &&
    effect.a >= 0 && effect.a < effect.b && effect.b < points.length &&
    typeof effect.value_changed === 'boolean' &&
    [effect.changed_rows, effect.eligibility, effect.values].every(n => Number.isSafeInteger(n) && n >= 0 && n <= effect.changed_rows)
  return { question: item.question, impact: measured ? effect : undefined }
}

// Decode the current server controls only. Never infer one from proposal text,
// a historical offer, a trial result or the contents of a verification report.
export function registrationView(item: Data): Registration | undefined {
  const r: Registration = item.progress?.registration
  if (historical(item) || !id(item.id) || !Number.isSafeInteger(item.revision) || item.revision < 1 ||
    !r || !id(r.issue_id) || (item.progress.issue_id && r.issue_id !== item.progress.issue_id) ||
    !id(r.version) || !['open', 'confirmed', 'withdrawn', 'deferred'].includes(r.status) ||
    !Array.isArray(r.actions) || !Array.isArray(r.options) || (r.period != null && !interval(r.period))) return
  const receipt = r.receipt
  if (receipt != null && (receipt.revision !== item.revision || !id(receipt.action_id) ||
    !id(receipt.head) || !['propose', 'register', 'withdraw', 'restore', 'defer', 'trial'].includes(receipt.kind) ||
    typeof receipt.registration_id !== 'string')) return
  if (!r.options.every(o => o && id(o.id) && id(o.label) && Number.isSafeInteger(o.index) && o.index >= 0 &&
    o.execution && typeof o.execution === 'object' && !Array.isArray(o.execution) && Array.isArray(o.items) &&
    o.items.every(i => i && id(i.id) && id(i.label) && Object.hasOwn(i, 'value')) &&
    distinct(o.items.map(i => i.id))) || !distinct(r.options.map(o => o.id)) ||
    !distinct(r.options.map(o => o.index)) ||
    (r.confirmed_option != null && !r.options.some(o => o.id === r.confirmed_option))) return
  return r
}

export function memberKeys(option: Option): string[] {
  const keys = option.execution.roster?.keys
  return Array.isArray(keys) && keys.every(id) && distinct(keys) ? keys : []
}

// A spreadsheet paste is a rectangular list, in the displayed column order.
// Do not trim member values, convert codes to numbers or silently drop rows.
export function pastedMembers(text: string, width: number): Member[] | undefined {
  const rows = text.replaceAll('\r\n', '\n').split('\n')
  if (rows.at(-1) === '') rows.pop()
  const result: Member[] = []
  for (const row of rows) {
    const [day, ...keys] = row.split('\t')
    if (!date(day) || keys.length !== width || !keys.every(id)) return
    result.push([day, keys])
  }
  return result.length ? result : undefined
}

// Report input errors against the wire format. Source independence, actual
// membership and authority are all rechecked on the server.
export function rosterError(period: Period, members: Member[], width: number) {
  if (!interval(period)) return '请填写起日和晚于起日的截止日。'
  const days = (Date.parse(period.end) - Date.parse(period.start)) / 86400000
  if (days > 3660) return '登记期间最多 3660 天。'
  if (!width || !members.length || members.length > 50000) return '请填写 1 至 50000 行应报对象。'
  const seen = new Set<string>(), covered = new Set<string>()
  for (const [i, [day, keys]] of members.entries()) {
    if (!date(day) || day < period.start || day >= period.end) return '第 ' + (i + 1) + ' 行需填写期间内的业务日。'
    if (keys.length !== width || !keys.every(k => id(k) && [...k].length <= 256))
      return '第 ' + (i + 1) + ' 行须填全业务键，每项最多 256 字。'
    const key = JSON.stringify([day, keys])
    if (seen.has(key)) return '第 ' + (i + 1) + ' 行的业务日和业务键重复。'
    seen.add(key)
    covered.add(day)
  }
  if (covered.size !== days) return '清单应覆盖每个业务日，仍缺 ' + (days - covered.size) + ' 天。'
}

export function selectionRequest(item: Data, action: 'register' | 'withdraw' | 'restore' | 'defer', draft?: Signature) {
  const view = registrationView(item)
  if (!view?.actions.includes(action)) return
  const bind = (detail: Data) => ({
    revision: item.revision, issue_id: view.issue_id,
    selection: { action, version: view.version, ...detail },
  })
  if (action === 'defer') return bind({})
  if (action === 'withdraw' || action === 'restore') {
    const registration_id = view.receipt?.registration_id
    return id(registration_id) ? bind({ registration_id }) : undefined
  }
  if (action !== 'register' || !draft || draft.independent !== true || draft.complete !== true || !interval(draft.period)) return
  const option = view.options.find(o => o.id === draft.option_id)
  if (!option?.items.length) return
  const item_ids = option.items.map(i => i.id)
  const signed = new Set(draft.item_ids)
  if (draft.item_ids.length !== item_ids.length || !item_ids.every(k => signed.has(k))) return
  if (rosterError(draft.period, draft.members, memberKeys(option).length)) return
  const { start, end } = draft.period
  const checks = option.review
  if (!checks || checks.missing.length || !id(checks.version) || !id(checks.domain) ||
      draft.domain !== checks.domain || checks.period?.start !== start || checks.period?.end !== end) return
  const paragraphs = checks.paragraphs.map(p => {
    const row = draft.paragraphs?.[p.id]
    return { id: p.id, action: row?.action, basis: row?.basis }
  })
  const differences = checks.differences.map(d => d.id)
  if (!paragraphs.length || !distinct(paragraphs.map(p => p.id)) || !distinct(differences) ||
    paragraphs.length !== Object.keys(draft.paragraphs ?? {}).length ||
    !paragraphs.every(p => id(p.id) && id(p.basis) && id(p.action) &&
      ['used', 'outside', 'not_applicable'].includes(p.action)) ||
    (draft.differences?.length ?? 0) !== differences.length ||
    !differences.every(k => id(k) && draft.differences?.includes(k))) return
  const review = { version: checks.version, paragraphs, differences, domain: checks.domain }
  return bind({ option_id: option.id, registration: {
    item_ids, period: { start, end }, members: draft.members.map(([day, keys]) => [day, [...keys]]),
    independent: draft.independent, complete: draft.complete, review,
  } })
}
