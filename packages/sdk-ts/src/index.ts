/**
 * `@agentlab/sdk` — Type-safe TypeScript Client SDK for AgentLab Full Harness.
 *
 * Mirrors OpenCode's `@opencode-ai/sdk` client architecture for interacting with
 * Harness sessions, live SSE event streams, Epistemic LSP diagnostics,
 * cell-level evidence snapshots, subagents, DAG workflow solidification, and SHA-256 sealing.
 */

export type HarnessMode = 'explore' | 'governed' | 'architect'
export type IssuanceTier = 'formal' | 'degraded' | 'withheld'
export type PermissionDecision = 'once' | 'always' | 'reject'

export interface DiagnosticItem {
  code: string
  severity: 'error' | 'warning' | 'info'
  source: 'sqlcheck' | 'coverage' | 'caliber' | 'evidence' | 'claims' | 'governance'
  message: string
  for_model?: string
  target?: string | null
  detail?: Record<string, unknown>
}

export interface CaliberProof {
  status: 'equivalent_proven' | 'caliber_direct' | 'related_caliber' | 'ad_hoc_reasoning'
  metric_key?: string | null
  metric_name?: string | null
  compiled_sql?: string | null
  diffs: Array<{ aspect: string; text: string; query?: unknown; caliber?: unknown }>
  summary: string
}

export interface EvidenceEntry {
  kind: 'query' | 'analysis' | 'metric' | 'knowledge' | 'attribution_tree'
  alias: string
  artifact?: string
  schema_artifact?: string
  source?: string
  sql?: string
  columns?: string[]
  row_count?: number
  truncated?: boolean
  elapsed_ms?: number
  caliber_proof?: CaliberProof | null
  zero_columns?: string[]
  op?: string
  verdict?: string
  metric_key?: string
  metric_name?: string
  enriched_events?: string[]
  pruned_background_events?: string[]
}

export interface AttributionTree {
  alias: string
  artifact?: string
  kind: 'attribution_tree'
  mode: HarnessMode
  metric_key: string
  metric_name: string
  datasource: string
  base_period: string
  target_period: string
  time_grain: string
  verdict: 'normal_fluctuation' | 'partial_target_halted' | 'attributed' | 'localized_without_events'
  epistemic_tier: string
  epistemic_notice: string
  used_unconfirmed_topology: boolean
  unconfirmed_items: string[]
  pending_proposed_count: number
  stages: {
    l0_gate: Record<string, unknown>
    l1_factors: Record<string, unknown>
    l2_entities: Record<string, unknown>
    l3_topology_events: Record<string, unknown>
  }
  evidence_refs: string[]
}

export interface PermissionRequest {
  id: string
  session_id: string
  turn_id?: string | null
  category: string
  tool_name: string
  summary: string
  arguments: Record<string, unknown>
  status: 'pending' | 'approved_once' | 'approved_always' | 'rejected'
  created_at: string
  resolved_at?: string | null
  note?: string
}

export interface SolidifiedWorkflow {
  workflow_id: string
  name: string
  graph_hash: string
  nodes_count: number
  metrics_count: number
  lint_valid: boolean
  lint_issues: Array<{ level: string; message: string; node_id?: string | null }>
  studio_path: string
}

export interface HarnessTurn {
  id: string
  run_id: string
  kind: 'primary' | 'subagent' | 'attribution'
  subagent?: string
  mode: HarnessMode
  prompt: string
  raw_source?: string
  answer: string
  tier: IssuanceTier
  stats?: Record<string, number>
  diagnostics: DiagnosticItem[]
  caliber_matches?: Record<string, CaliberProof>
  attribution_tree?: AttributionTree | null
  reconciliation?: {
    compared: boolean
    primary_alias?: string
    primary_sql?: string
    blind_sql?: string
    sql_equivalent?: boolean
    differences?: Array<{ aspect: string; text: string }>
  }
  tool_trace?: Array<{ call_id: string; tool: string; args: Record<string, unknown>; ok: boolean; error?: string }>
  repairs_attempted?: number
  seal?: {
    run_id: string
    doc_artifact: string
    manifest_hash: string
    manifest_seq: number
    tier: IssuanceTier
    sealed_at: string
  }
  created_at: string
}

export interface HarnessSessionSummary {
  id: string
  title: string
  mode: HarnessMode
  status: string
  turns_count: number
  evidence_count: number
  latest_tier?: IssuanceTier | null
  latest_run_id?: string | null
  parent_session_id?: string | null
  solidified_workflows: SolidifiedWorkflow[]
  created_at: string
  updated_at: string
}

export interface HarnessSession extends HarnessSessionSummary {
  workspace_root: string
  config_path?: string | null
  config: Record<string, unknown>
  evidence_catalog: Record<string, EvidenceEntry>
  turns: HarnessTurn[]
  pending_permissions?: PermissionRequest[]
  latest_manifest_hash?: string | null
}

export interface HarnessEvent {
  seq: number
  type: string
  session_id: string
  turn_id?: string | null
  run_id?: string | null
  ts: string
  data: Record<string, unknown>
}

export interface HarnessStatus {
  version: string
  workspace_root: string
  config_path?: string | null
  config: Record<string, unknown>
  modes: Array<{ name: HarnessMode; label: string; description: string }>
  subagents: Array<{ name: string; label: string; description: string }>
  pending_permissions: PermissionRequest[]
  sessions_count: number
}

export interface HarnessClientOptions {
  baseUrl?: string
  headers?: Record<string, string>
  fetchImpl?: typeof fetch
}

export function createHarnessClient(options: HarnessClientOptions = {}) {
  const baseUrl = (options.baseUrl ?? '').replace(/\/$/, '')
  const fetchFn = options.fetchImpl ?? fetch
  const baseHeaders: Record<string, string> = {
    'X-AgentLab-Request': '1',
    ...(options.headers ?? {}),
  }

  async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
    const res = await fetchFn(`${baseUrl}${path}`, {
      ...init,
      credentials: 'same-origin',
      headers: {
        ...(init.body ? { 'Content-Type': 'application/json' } : {}),
        ...baseHeaders,
        ...((init.headers as Record<string, string>) ?? {}),
      },
    })
    if (!res.ok) {
      let detail = `${res.status} ${res.statusText}`
      try {
        const body = (await res.json()) as { detail?: string; message?: string }
        detail = body.detail || body.message || detail
      } catch {
        // ignore JSON parse failure
      }
      throw new Error(detail)
    }
    return (await res.json()) as T
  }

  return {
    status: () => requestJson<HarnessStatus>('/api/harness/status'),

    workspace: {
      init: (directory?: string, name?: string) =>
        requestJson<Record<string, unknown>>('/api/harness/workspace/init', {
          method: 'POST',
          body: JSON.stringify({ directory, name }),
        }),
      sync: (directory?: string) =>
        requestJson<Record<string, unknown>>('/api/harness/workspace/sync', {
          method: 'POST',
          body: JSON.stringify({ directory }),
        }),
      export: (directory?: string) =>
        requestJson<Record<string, unknown>>('/api/harness/workspace/export', {
          method: 'POST',
          body: JSON.stringify({ directory }),
        }),
    },

    sessions: {
      list: (limit = 50) =>
        requestJson<{ sessions: HarnessSessionSummary[] }>(`/api/harness/sessions?limit=${limit}`),
      create: (input: {
        title?: string
        mode?: HarnessMode
        model?: Record<string, unknown>
        permissions?: Record<string, string>
      } = {}) =>
        requestJson<HarnessSession>('/api/harness/sessions', {
          method: 'POST',
          body: JSON.stringify(input),
        }),
      get: (sessionId: string) => requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`),
      update: (sessionId: string, patch: { mode?: HarnessMode; title?: string; permissions?: Record<string, string> }) =>
        requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`, {
          method: 'PATCH',
          body: JSON.stringify(patch),
        }),
      fork: (sessionId: string, title?: string) =>
        requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/fork`, {
          method: 'POST',
          body: JSON.stringify({ title }),
        }),
      runTurn: (sessionId: string, prompt: string, mode?: HarnessMode) =>
        requestJson<HarnessTurn>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/turns`, {
          method: 'POST',
          body: JSON.stringify({ prompt, mode, stream: false }),
        }),
      async *streamTurn(
        sessionId: string,
        prompt: string,
        opts: { mode?: HarnessMode; interactivePermissions?: boolean; signal?: AbortSignal } = {},
      ): AsyncGenerator<HarnessEvent, void, undefined> {
        const res = await fetchFn(`${baseUrl}/api/harness/sessions/${encodeURIComponent(sessionId)}/turns`, {
          method: 'POST',
          credentials: 'same-origin',
          signal: opts.signal,
          headers: {
            'Content-Type': 'application/json',
            ...baseHeaders,
          },
          body: JSON.stringify({
            prompt,
            mode: opts.mode,
            stream: true,
            interactive_permissions: opts.interactivePermissions ?? true,
          }),
        })
        if (!res.ok || !res.body) {
          throw new Error(`Stream failed: ${res.status} ${res.statusText}`)
        }
        const reader = res.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''
        while (true) {
          const { value, done } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true })
          const blocks = buffer.split('\n\n')
          buffer = blocks.pop() ?? ''
          for (const block of blocks) {
            let evType = 'message'
            const dataLines: string[] = []
            for (const rawLine of block.split('\n')) {
              const line = rawLine.trimEnd()
              if (line.startsWith('event:')) evType = line.slice(6).trim()
              else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
            }
            if (dataLines.length > 0) {
              const parsed = JSON.parse(dataLines.join('\n')) as HarnessEvent
              if (!parsed.type) parsed.type = evType
              yield parsed
            }
          }
        }
      },
      replyPermission: (sessionId: string, requestId: string, decision: PermissionDecision, note = '') =>
        requestJson<PermissionRequest>(
          `/api/harness/sessions/${encodeURIComponent(sessionId)}/permissions/${encodeURIComponent(requestId)}`,
          {
            method: 'POST',
            body: JSON.stringify({ decision, note }),
          },
        ),
      getEvidence: (sessionId: string, alias: string) =>
        requestJson<{
          session_id: string
          alias: string
          entry: EvidenceEntry
          snapshot?: {
            columns: string[]
            rows: unknown[][]
            row_count: number
            sql: string
            source: string
            elapsed_ms: number
          }
          sha256_verified: boolean
        }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/evidence/${encodeURIComponent(alias)}`),
      triggerSubagent: (sessionId: string, subagentName: string, task?: string) =>
        requestJson<HarnessTurn>(
          `/api/harness/sessions/${encodeURIComponent(sessionId)}/subagents/${encodeURIComponent(subagentName)}`,
          {
            method: 'POST',
            body: JSON.stringify({ task }),
          },
        ),
      attribute: (
        sessionId: string,
        body: {
          metric_key: string
          target_period?: string
          base_period?: string
          date_from?: string
          date_to?: string
          time_grain?: string
          max_object_hops?: number
          force_drill?: boolean
          mode?: HarnessMode
        },
      ) =>
        requestJson<HarnessTurn>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/attribute`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      solidify: (sessionId: string, body: { name?: string; description?: string; report_template?: string } = {}) =>
        requestJson<SolidifiedWorkflow>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/solidify`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      verify: (sessionId: string) =>
        requestJson<{
          session_id: string
          sealed: boolean
          ok: boolean
          run_id?: string
          artifacts_total?: number
          artifacts_corrupted?: string[]
          manifest?: { ok: boolean; message: string; events: number; sealed_at: number }
        }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/verify`),
      bundleUrl: (sessionId: string) => `${baseUrl}/api/harness/sessions/${encodeURIComponent(sessionId)}/bundle.html`,
      proofUrl: (sessionId: string) => `${baseUrl}/api/harness/sessions/${encodeURIComponent(sessionId)}/proof.json`,
    },

    diagnostics: {
      checkSql: (datasource: string, sql: string) =>
        requestJson<{
          has_errors: boolean
          diagnostics: DiagnosticItem[]
          caliber_proof?: CaliberProof | null
        }>('/api/harness/diagnostics/sql', {
          method: 'POST',
          body: JSON.stringify({ datasource, sql }),
        }),
      verifyDraft: (draft: string, sessionId?: string, mode: HarnessMode = 'governed') =>
        requestJson<{
          tier: IssuanceTier
          markdown: string
          diagnostics: DiagnosticItem[]
          needs_repair: boolean
          repair_prompt: string
        }>('/api/harness/diagnostics/draft', {
          method: 'POST',
          body: JSON.stringify({ draft, session_id: sessionId, mode }),
        }),
    },

    ontology: {
      inspect: (includeProposed = true) =>
        requestJson<Record<string, unknown>>(`/api/harness/ontology?include_proposed=${includeProposed}`),
      discover: (body: { datasource?: string; source_ids?: string[]; note?: string; use_llm?: boolean; dry_run?: boolean } = {}) =>
        requestJson<Record<string, unknown>>('/api/harness/ontology/discover', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      review: (body: {
        subject_kind: 'entity' | 'metric'
        subject_key: string
        target_kind: 'binding' | 'caliber_param' | 'relation' | 'event_binding' | 'link'
        item_id: string
        status: 'confirmed' | 'verified' | 'rejected'
        reason?: string
      }) =>
        requestJson<Record<string, unknown>>('/api/harness/ontology/review', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
    },
  }
}
