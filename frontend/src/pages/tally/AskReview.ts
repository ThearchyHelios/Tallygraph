import type { Data, Plan, Query, Release } from './api'
import type { Principal } from '../../typesApp'

export type Question = {
  text: string
  release_id: string | null
  previous?: string
  source_ids: string[]
  consent: { provider: string; destination: string; approved: true }
}

export const executionFields = {
  metric: '业务指标', unit: '单位', population: '总体', goal: '查询目标', period: '查询期间', reference: '比较参照',
  windows: '实际取数窗口及偏移', clock: '业务时区和日界', comparison: '比较口径',
  previous_scope: '变更前的范围', path: '执行路径',
  groups: '分组', filters: '筛选条件', logic: '组合与否定范围', scope: '适用范围与输入',
  operations: '计算操作', sources: '数据来源', inheritance: '继承与隐式选择',
}

export type SegmentId = string | number
type Segment = {
  id: SegmentId; start: number; end: number; quote: string; use: string
  meaning: string | object; destination: unknown
}
export type Preview = {
  schema: 4; text: string; release_id: string; version: number; learned: boolean
  zone: string; today: string; previous: string | null; segments: Segment[]
  summary: string[]; execution: Record<keyof typeof executionFields, unknown>
}
type Basis = { preview: Preview; expires: number; day: string }
export type Pending = Basis & {
  stage: 'pending'; original: Question; token: string; executionId: string
}
export type Planned = Basis & {
  stage: 'planned'; request: Query; plan: Plan; key: string
}

const present = (v: unknown): v is string => typeof v === 'string' && !!v.trim()
const object = (v: unknown): v is Data => v !== null && typeof v === 'object' && !Array.isArray(v)
const strings = (v: unknown): v is string[] => Array.isArray(v) && v.every(x => typeof x === 'string')
const has = (v: Data, keys: string[]) => keys.every(k => Object.hasOwn(v, k))

export function account(me: Principal | null) {
  return me?.verified === true && (me.mode === 'local' || me.mode === 'oidc') && present(me.username)
    ? JSON.stringify([me.mode, me.username, me.role, me.groups, me.user_can_chat]) : ''
}

export type QuestionContext = {
  releases: Release[]; previous?: string; scope?: string[]; names?: string[]; initial?: string; initialRelease?: string
}

// Any change here remounts the form, disposing of consent, token, choices and plan together.
export function contextKey(actor: string, navigation: string, context: QuestionContext) {
  return JSON.stringify([actor, navigation, context.initial, context.initialRelease,
    context.previous, context.scope, context.names, context.releases])
}

export function available(r: Release) {
  return r.active === true && r.paused === false && !r.needs_types && r.uses.includes('explore')
}

// Bind the local calendar at dispatch. The displayed time basis comes from the server.
function dayAt(time: number, zone: string) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: zone, dateStyle: 'short' }).format(time)
}

export function current(basis: Basis, now = Date.now()) {
  return now < basis.expires && dayAt(now, basis.preview.zone) === basis.day
}

function hasMeaning(value: unknown) {
  return present(value) || (typeof value === 'object' && value !== null && Object.keys(value).length > 0)
}

function exactSegments(text: string, segments: Segment[]) {
  const points = Array.from(text)
  if (!Array.isArray(segments) || !segments.length || segments.length > points.length) return false
  const ids = new Set<SegmentId>()
  let end = 0
  for (const part of segments) {
    if (!object(part) || !(present(part.id) || (Number.isSafeInteger(part.id) && part.id >= 0)) ||
        typeof part.id !== typeof segments[0].id || ids.has(part.id) || !present(part.use) ||
        !hasMeaning(part.meaning) || !Object.hasOwn(part, 'destination') ||
        !Number.isSafeInteger(part.start) || !Number.isSafeInteger(part.end) ||
        part.start < end || part.end <= part.start || part.end > points.length ||
        points.slice(end, part.start).join('').trim() ||
        points.slice(part.start, part.end).join('') !== part.quote) return false
    ids.add(part.id)
    end = part.end
  }
  return !points.slice(end).join('').trim()
}

// The first response is display-only. Never treat an old one-step request as an approval.
export function readPreview(response: Data, original: Question, releases: Release[], sentAt: number): Pending {
  const { preview: p, confirmation: c } = response
  const matches = releases.filter(r => r.release_id === p?.release_id)
  const release = matches[0]
  if (Object.hasOwn(response, 'request') || response.rejected || response.question ||
      !object(p) || p.schema !== 4 || p.text !== original.text || !present(p.release_id) ||
      matches.length !== 1 || !available(release) || !Number.isSafeInteger(p.version) ||
      release.version !== p.version || !!release.learned !== p.learned ||
      (original.release_id !== null && p.release_id !== original.release_id) ||
      p.previous !== (original.previous ?? null) || !present(p.zone) || p.zone !== release.calendar.zone ||
      !present(p.today) || !strings(p.summary) || !exactSegments(p.text, p.segments) ||
      !object(p.execution) || !has(p.execution, Object.keys(executionFields)) ||
      !object(c) || !present(c.token) || !present(c.execution_id) || !present(c.expires_at) || c.expires_at[10] !== 'T' ||
      !(c.expires_at.endsWith('Z') || c.expires_at.endsWith('+00:00'))) {
    throw new Error('无法核对本次预览与原问题，请重新发起。')
  }
  const pending: Pending = {
    stage: 'pending', original, preview: p as Preview, token: c.token, executionId: c.execution_id,
    expires: Date.parse(c.expires_at), day: dayAt(sentAt, p.zone),
  }
  if (!current(pending)) throw new Error('预览已失效，请重新发起。')
  return pending
}

export function decisionBody(pending: Pending, choice: 'accept' | 'reject', checked: ReadonlySet<SegmentId>, whole: boolean) {
  if (!current(pending)) throw new Error('预览已失效，请重新发起。')
  const { token, original } = pending
  if (choice === 'reject') return { ...original, confirmation: { token, decision: choice } }
  const ids = pending.preview.segments.map(s => s.id)
  if (choice !== 'accept' || whole !== true || checked.size !== ids.length || !ids.every(id => checked.has(id)))
    throw new Error('请逐段核对，再确认完整执行条件。')
  return { ...original, confirmation: {
    token, decision: choice, segment_ids: ids, execution_id: pending.executionId,
  } }
}

// JSON object order can change after storage. Array order (notably segment IDs) must not.
function sameValue(a: unknown, b: unknown): boolean {
  if (a === b) return true
  if (Array.isArray(a) && Array.isArray(b))
    return a.length === b.length && a.every((value, i) => sameValue(value, b[i]))
  return object(a) && object(b) && Object.keys(a).length === Object.keys(b).length &&
    Object.keys(a).every(k => Object.hasOwn(b, k) && sameValue(a[k], b[k]))
}

// The second response carries the settled event. A challenge cannot stand in for that event.
function matchesReceipt(response: Data, pending: Pending) {
  const proof = response.confirmation
  return object(proof) && !Object.hasOwn(proof, 'token') && proof.decision === 'accept' &&
    present(proof.preview_id) && present(proof.event_id) && present(proof.actor) && present(proof.proposal_hash) &&
    present(proof.issued_at) && present(proof.confirmed_at) &&
    Date.parse(proof.issued_at) <= Date.parse(proof.confirmed_at) && Date.parse(proof.confirmed_at) < pending.expires &&
    proof.execution_id === pending.executionId && sameValue(response.preview, pending.preview) &&
    sameValue(proof.segment_ids, pending.preview.segments.map(s => s.id))
}

// Only the second response supplies a request. Do not patch it from the preview,
// an editable form, a prior record or the plan, even for manual definitions.
export function reviewedRequest(response: Data, pending: Pending): Query {
  const q = response.request
  const { original, preview } = pending
  if (!current(pending) || response.schema !== 4 || response.rejected || !matchesReceipt(response, pending) || response.question ||
      !has(response, ['reading', 'routes', 'summary', 'audit', 'previous', 'prior', 'manifest', 'request_hash']) ||
      !present(response.request_hash) || response.previous !== preview.previous || !object(q) ||
      q.release_id !== preview.release_id || q.question !== original.text ||
      ['confirmation', 'token', 'preview', 'reading'].some(field => Object.hasOwn(q, field)) ||
      (original.source_ids.length && (!strings(q.source_ids) || !q.source_ids.length ||
       !q.source_ids.every(id => original.source_ids.includes(id))))) {
    throw new Error('未取得与本次复核对应的请求，请重新发起。')
  }
  return q as Query
}

export function hasPath(plan: Plan) {
  return present(plan.plan_id) && present(plan.selected) && (plan.status === 'ready' || plan.status === 'partial')
}

export function executionBody(review: Planned) {
  const { plan, request, key } = review
  if (!current(review) || !hasPath(plan) || !present(key)) throw new Error('没有可用的本次计划。')
  return { request, plan_id: plan.plan_id, key, allow_partial: plan.status === 'partial' }
}
