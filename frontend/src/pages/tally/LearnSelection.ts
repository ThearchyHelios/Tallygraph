import type { Data, Period } from './api'

import type { TallyRosterBinding, TallyExceptionDisposition, TallyRegistrationCommandV2, TallyReviewPacket } from '@agentlab/sdk'
export type Option = {
  id: string
  index: number
  label: string
  execution: Data
  items: { id: string; label: string; value: unknown }[]
}
export type Registration = {
  lifecycle?: 'pending_trial' | 'active'
  re_review_required?: boolean
  enterprise_floor?: 'L2' | 'L3'
  as_of?: string | null
  fact_controls?: Record<string, TallyRosterBinding>
  assurance_level?: 'L2' | 'L3'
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
  semantics: boolean
  authority: boolean
  independent: boolean
  dispositions: Record<string, TallyExceptionDisposition['action']>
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
    (r.re_review_required != null && (typeof r.re_review_required !== 'boolean' ||
      (r.re_review_required && r.lifecycle !== 'pending_trial'))) ||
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

export function selectionRequest(item: Data, action: 'withdraw' | 'restore' | 'defer') {
  const view = registrationView(item)
  if (!view?.actions.includes(action)) return
  const reg = view.receipt?.registration_id
  if (action !== 'defer' && (!['withdraw', 'restore'].includes(action) || !id(reg))) return
  return { revision: item.revision, issue_id: view.issue_id,
    selection: { action, version: view.version, ...(action === 'defer' ? {} : { registration_id: reg }) } }
}

export function factsOf(option: Option): { id: string; fact: Data }[] {
  const main = option.execution.fact
  if (!main && option.execution.composite && option.execution.semantic_projection) return []
  return [{ id: main?.fact_id || 'base', fact: main },
    ...(option.execution.extra_facts || []).map((fact: Data) => ({ id: fact.fact_id || fact.table, fact }))]
}

export function controlTables(item: Data, option: Option, level: 'L2' | 'L3', fact = option.execution.fact?.table) {
  const facts = new Set(factsOf(option).map(x => x.fact?.table))
  const tables = item.tables
  if (!fact || !tables?.[fact]) return []
  return Object.keys(tables).filter(k => {
    const t = tables[k]
    return !facts.has(k) && (level === 'L2' || (id(t.snapshot_id) && t.source_id !== tables[fact].source_id))
  })
}

export function packetCommand(item: Data, packet: TallyReviewPacket, input: Signature): TallyRegistrationCommandV2 | undefined {
  const view = registrationView(item)
  const binding = packet.recommended_roster
  const level = packet.achieved_assurance
  if (!view?.actions.includes('register') || packet.study_id !== item.id || packet.head_revision !== item.revision ||
      !view.options.some(o => o.index === packet.selected_variant_index) || !interval(packet.period) ||
      ![packet.packet_id, packet.option_digest, packet.actor_id, packet.authority_digest, packet.evidence_digest].every(id) ||
      !binding || !Number.isSafeInteger(binding.row_count) || binding.row_count < 0 || !id(binding.source_id) || !id(binding.table) || !id(binding.content_digest) ||
      input.semantics !== true || input.authority !== true) return
  if (level === 'L3') {
    if (binding.mode !== 'L3_roster_snapshot' || !id(binding.snapshot_id) || input.independent !== true) return
  } else if (level !== 'L2' || view.enterprise_floor === 'L3' || binding.mode !== 'L2_batch_control') return
  const option = view.options.find(o => o.index === packet.selected_variant_index)!
  const controls = packet.fact_controls ?? (option.execution.composite && !option.execution.fact ? {} : undefined)
  const signed: Record<string, TallyRosterBinding> = Object.create(null)
  if (packet.rule_conflicts?.length) return
  if (controls || option.execution.semantic_projection || option.execution.extra_facts?.length) {
    const facts = factsOf(option)
    if (!controls || !id(packet.semantic_projection?.combined_digest) || !distinct(facts.map(f => f.id)) ||
        Object.keys(controls).length !== facts.length) return
    for (const fact of facts) {
      const b = controls[fact.id]
      if (!b || ![b.source_id, b.table, b.content_digest].every(id) || !Number.isSafeInteger(b.row_count) || b.row_count < 0) return
      const independent = b.mode === 'L3_roster_snapshot'
      if (independent ? !id(b.snapshot_id) || input.independent !== true : b.mode !== 'L2_batch_control' || level === 'L3') return
      const { mode, source_id, table, snapshot_id, row_count, content_digest, allow_empty_days } = b
      signed[fact.id] = { mode, source_id, table, snapshot_id, row_count, content_digest, allow_empty_days,
        independent_attested: independent }
    }
    if (!option.execution.composite && !Object.values(signed).some(b => b.mode === binding.mode && b.source_id === binding.source_id &&
        b.table === binding.table && b.content_digest === binding.content_digest && b.snapshot_id === binding.snapshot_id &&
        b.allow_empty_days === binding.allow_empty_days && b.row_count === binding.row_count)) return
  }
  const keys = packet.exceptions.map(x => x.item_id)
  if (!distinct(keys) || keys.length !== Object.keys(input.dispositions).length ||
      !keys.every(k => id(k) && ['apply', 'exclude'].includes(input.dispositions[k]))) return
  const { mode, source_id, table, snapshot_id, row_count, content_digest, allow_empty_days } = binding
  return {
    study_id: item.id, packet_id: packet.packet_id, expected_head_revision: item.revision,
    option_digest: packet.option_digest, variant_index: packet.selected_variant_index,
    period: { start: packet.period.start, end: packet.period.end }, assurance_level: level,
    ...(controls && { fact_controls: signed }),
    roster_binding: { mode, source_id, table, snapshot_id, row_count, content_digest, allow_empty_days,
      independent_attested: level === 'L3' },
    exception_dispositions: keys.map(item_id => ({ item_id, action: input.dispositions[item_id] })),
    confirm_semantics: true, confirm_authority: true,
  }
}
