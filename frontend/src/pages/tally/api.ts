import { useCallback, useEffect, useRef, useState } from 'react'
import { createTallyClient } from '@agentlab/sdk'
import type { BlindAcceptanceReceiptV5, CutoverRegistryEntryV5 } from '@agentlab/sdk'
import { get, post, request } from '../../api/http'
import { errorMessage } from '../../lib/errors'

export const read = <T>(path: string, signal?: AbortSignal) => get<T>('/tally' + path, { signal })
export const send = <T>(path: string, body: unknown = {}) => post<T>('/tally' + path, body)
export const patch = <T>(path: string, body: unknown = {}) =>
  request<T>('/tally' + path, { method: 'PATCH', body: JSON.stringify(body) })
export const submitDraft = (path: string, body: unknown, key: string) =>
  request<Data>('/tally' + path, { method: 'POST', body: JSON.stringify(body), headers: { 'Idempotency-Key': key } })
export function actionKey(): string {
  const c = globalThis.crypto
  if (typeof c?.randomUUID === 'function') return c.randomUUID()
  if (typeof c?.getRandomValues === 'function') {
    const bytes = c.getRandomValues(new Uint8Array(16))
    bytes[6] = (bytes[6] & 0x0f) | 0x40
    bytes[8] = (bytes[8] & 0x3f) | 0x80
    const hex = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
  }
  return `tg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}-${Math.random().toString(36).slice(2, 10)}`
}
// The SDK includes /api in its paths. The application transport adds it.
export const investigations = createTallyClient(<T>(path: string, init?: RequestInit) => {
  const route = path.replace(/^\/api\//, '/')
  // Signed exchange envelopes must survive inline verification byte-for-byte.
  if (route === '/tally/v2/exchange/export' || route === '/tally/v2/exchange/import')
    return request<T>(route, { ...init, preserveRawJson: true })
  return request<T>(route, init)
})
export const investigationEdition = 'tae.investigation/4.0.0'

// Use the same authenticated SDK transport for platform actions.
export function rollbackRoute(entry: CutoverRegistryEntryV5) {
  const { tenant_id, space_id, object_id, purpose, entry_id, revision } = entry
  return investigations.rollbackCutoverRoute({ tenant_id, space_id, object_id, purpose, entry_id, expected_revision: revision })
}

export async function verifyReceipt(receipt: BlindAcceptanceReceiptV5) {
  const proof = await investigations.verifyBlindReceipt(receipt.receipt_id)
  if (proof.verified !== true || proof.scope !== 'offline' || proof.receipt_id !== receipt.receipt_id
      || proof.case_id !== receipt.case_id || proof.receipt_digest !== receipt.receipt_digest
      || proof.frozen_core_digest !== receipt.frozen_core_digest_before || proof.accepted !== receipt.accepted
      || proof.generality_zero_core_edits !== receipt.generality_zero_core_edits)
    throw new Error('复核结果与当前回执不一致，请刷新后重试。')
  return proof
}
export type Data = Record<string, any>
export type Period = { start: string; end: string }
export type Cap = 'C01' | 'C02' | 'C03' | 'C04' | 'C05' | 'C06' | 'C07' | 'C08' | 'C09' | 'C10'
export const operations: Record<string, string> = {
  C01: '原值', C02: '分组', C03: '汇总', C04: '比较', C05: '加和分解',
  C06: '组内与结构', C07: '公式分解', C08: '多维排查', C09: '业务调查', C10: '跨版对照',
}
export const kinds: Record<string, string> = {
  investigation_v4: '多轮调查',
  analysis: '分析', analysis_v2: '统一定义分析', investigation: '调查', version: '跨版对照', observation: '观测',
  bitemporal: '双时间重述', query_v2: '统一定义取数', report: '报告', correction: '更正', supplement: '补证', query: '取数', reanalyze: '重新分析', monitor: '监控',
}
export const refKinds: Record<string, string> = { actual: '实际', target: '目标', statistical: '统计基线', forecast: '预测', scenario: '情景' }
export const uses: Record<string, string> = { explore: '问数', report: '报告', monitor: '监控', workflow: '工作流', investigation: '调查', restate: '跨版重述' }
export const tiers: Record<string, string> = { formal: '通过核验', degraded: '受限出具', withheld: '暂缓出具' }
export const assessments: Record<string, string> = { supported: '有支持', contradicted: '有反证', conflict: '存在冲突', unresolved: '未决' }
export type Release = {
  learned?: boolean; composite?: boolean; needs_types?: boolean; trust_label?: string; supports_as_of?: boolean; graph_format?: string
  release_id: string; name: string; version: number; generation: number; active: boolean; paused: boolean
  object_id: string; space_id: string; binding_key: string; description: string; population: string
  model_revision: string; binding_revision: string; manifest: string; owner: string; basis: string
  unit: string; format: 'number' | 'percent'; digits: number; uses: string[]; operations: Cap[]; disabled: Cap[]
  dimensions: Record<string, { label: string; role: string; membership: string; required_filter: boolean }>
  hypotheses: Record<string, { label: string; subject: string; alternative: string; limit: string; signal: string; mode: string }>
  inquiry_scopes?: Record<string, { label: string; hypothesis: string; subject: string; asset?: string; start: string; end: string; authority: string }>
  references: Record<string, { kind: string; label: string; period: Period }>
  calendar: { zone: string; cutoff: string; closed_through: string | null }
  scalar: boolean; ratio: [string, string] | null; additive: boolean; formula: boolean
  paths: { key: string; kind: string }[]; measures: Record<string, Data>; formulas: Record<string, Data>
  direction: string; output: string; comparison: string
}
export type Catalog = { releases: Release[]; builder: boolean; admin: boolean }
export type Filter = { dimension: string; members: string[]; op: 'in' | 'exclude' }
export type Options = {
  operations: Cap[]; preferred?: Cap[]; groups: string[]; players: 'direct' | 'underlying'
  method: 'auto' | 'shapley' | 'integral' | 'lmdi'
  search: { depth: number; support: number; direction: 'both' | 'down' | 'up'; limit: number; max_candidates: number }
}
export type Logic = number | { not: Logic } | { all: Logic[] } | { any: Logic[] }
export type Query = Options & {
  logic?: Logic | null
  release_id: string; period: Period; reference: { kind: string; period?: Period; previous?: boolean; approved_id?: string } | null
  filters: Filter[]; implementation?: string | null; question?: string; row_budget?: number; query_budget?: number; as_of?: string | null
  source_ids?: string[]
}
export type Plan = {
  plan_id: string; status: 'blocked' | 'partial' | 'ready'; choices: Data[]; selected: string | null
  windows: Record<string, Period & { from: string; until: string; zone: string }>
  needs: { operation: string; required: boolean; materials: string[] }[]; reference?: Data; request: Query
}
export type Point = {
  id: string; side: string; groups: string[]; cells: Data[]; parent: Data; partition: Data; receipts: Data[]
  parent_origin: string; coverage: Data; coordinate: Data; window: Period & { from: string; until: string; zone: string }
  sources?: Data; fingerprint: string
}
export type Analysis = {
  status: string; checks: Data[]; edition: string; options: Options; missing: string[]; comparison?: Data
  views: Record<string, Data>; claims: Data[]
}
export type Result = {
  trust_label?: string
  superseded?: { current: string; reason: string }
  id: string; kind: string; request: Query; action_id: string; created_at: string; expires_at: string; actor: string
  release: Release; owned: boolean; fingerprint: string; run_id?: string; observations: Record<string, Point>
  analysis?: Analysis; plan?: Plan; tier?: string; notices: Data[]; origin?: Data
  excluded_corrections?: { id: string; reason: string }[]
  investigation?: Data; version_analysis?: Data; report?: Data; parents: string[]
  replay?: { available: boolean; edition?: string; fingerprint?: string; manifest?: Data }
  validity?: { state: 'original' | 'partial' | 'changed'; invalidated: Cap[]; remaining: Cap[] }
}

export function useJob() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const active = useRef(false)
  const run = useCallback(async (fn: () => Promise<unknown>) => {
    if (active.current) return
    active.current = true
    setBusy(true)
    setError('')
    try { await fn() } catch (e) { setError(errorMessage(e)) }
    finally { active.current = false; setBusy(false) }
  }, [])
  return { busy, error, run, clear: () => setError('') }
}

export function useRemote<T>(path: string | null, refresh = 0) {
  const [state, update] = useState<{ path: string; data?: T; error?: string }>({ path: '' })
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    const { signal } = controller
    read<T>(path, signal).then(data => { if (!signal.aborted) update({ path, data }) })
      .catch(e => { if (!signal.aborted) update({ path, error: errorMessage(e) }) })
    return () => controller.abort()
  }, [path, refresh])
  return state.path === path ? state : { data: undefined, error: undefined }
}

export const short = (id: string) => id?.slice(0, 10) || '—'
export const stamp = (t: string) => new Date(t).toLocaleString('zh-CN', { hour12: false })
export function offset(day: string, count: number) {
  if (!day) return ''
  const value = new Date(day + 'T00:00:00Z')
  value.setUTCDate(value.getUTCDate() + count)
  return Number.isFinite(value.valueOf()) ? value.toISOString().slice(0, 10) : ''
}
export function dayIn(zone: string) {
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(Date.now())
  const part = (key: string) => parts.find(p => p.type === key)?.value
  return `${part('year')}-${part('month')}-${part('day')}`
}
export function periodText(window?: Period) {
  if (!window) return '—'
  const last = offset(window.end, -1)
  return last === window.start ? last : `${window.start} 至 ${last}`
}
export const numeric = (v?: string | null) => {
  const [a, b = '1'] = String(v ?? '0').split('/')
  return Number(a) / Number(b)
}
// Presentation only. All comparisons, allocations, ranks and set unions are server outputs.
export function fmt(v?: string | number | null, unit = '', signed = false, digits = 2, percent = false) {
  if (v == null) return '—'
  const raw = String(v)
  if (!/^-?\d+(\/\d+)?$/.test(raw)) return raw + unit
  const [a, b = '1'] = raw.split('/')
  const n = BigInt(a), d = BigInt(b)
  if (!d) return '—'
  const scale = 10n ** BigInt(digits)
  const abs = (n < 0n ? -n : n) * (percent ? 100n : 1n)
  const rounded = (abs * scale * 2n + d) / (2n * d)
  const fraction = digits ? String(rounded % scale).padStart(digits, '0').replace(/0+$/, '') : ''
  const sign = n < 0n ? '−' : signed && n > 0n ? '+' : ''
  const text = (rounded / scale).toLocaleString('zh-CN') + (fraction ? '.' + fraction : '')
  return sign + (rounded === 0n && n !== 0n ? '<' + String(1 / Number(scale)) : text) + unit
}
export const metric = (v: string | null, r: Release) => fmt(v, r.unit, false, r.digits, r.format === 'percent')
export const change = (v: string, unit = '') => fmt(v, unit, true, 4)
export const pathLabel = (p: string) => p === 'workflow' ? '固定工作流' : '受管事实表'
