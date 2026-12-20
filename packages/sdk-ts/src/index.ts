/**
 * `@agentlab/sdk` — Type-safe TypeScript Client SDK for AgentLab Full Harness.
 *
 * Works in Node.js 18+, Edge runtimes, and browsers. Supports Bearer Access Keys (`agl_...`),
 * automatic retry with Retry-After backoff, typed errors, SSE streaming, OpenAI-compatible
 * completions, webhooks, tools, datasources, calibers, workflows, ontology, and SHA-256 verification.
 */

export type HarnessMode = 'explore' | 'governed' | 'architect'
export type IssuanceTier = 'formal' | 'degraded' | 'withheld'
export type PermissionDecision = 'once' | 'always' | 'reject'
export type DecisionStatus = 'RECOMMENDED' | 'NEEDS_INPUT' | 'REFUSED'
export type AutonomyLevel = 'L1' | 'L2' | 'L3' | 'L4'
export type CausalGrade =
  | 'deterministic_formula'
  | 'controlled_enrichment'
  | 'statistical_correlation'
  | 'explicit_assumption'
export type OverrideReasonCode =
  | 'strategic_customer'
  | 'unmodeled_constraint'
  | 'stale_fact'
  | 'risk_preference'
  | 'formula_bug'
  | 'external_negotiation'
  | 'other'

export interface DecisionOption {
  option_id: string
  summary: string
  is_baseline: boolean
  feasible: boolean
  constraint_violations: string[]
  projected_metrics: Record<string, number>
  metric_deltas_vs_baseline: Record<string, number>
  weighted_score?: number | null
  pareto_rank?: number | null
  strategy_tag?: string | null
  trade_offs: string[]
  action_params: Record<string, unknown>
  action_plan: Array<Record<string, unknown>>
  resource_claims: Array<Record<string, unknown>>
}

export interface DecisionOutput {
  decision_id: string
  request_id: string
  decision_domain: string
  session_id?: string | null
  run_id?: string | null
  manifest_hash?: string | null
  status: DecisionStatus
  autonomy_level: AutonomyLevel
  governance_tier?: 'sandbox' | 'governed'
  economic_audit?: Record<string, unknown> | null
  dimensional_checks?: Array<{ expr: string; severity: string; message: string }>
  method_used?: {
    method_id: string
    version: string
    execution_engine: string
    policy_version: string
  } | null
  recommended_option_id?: string | null
  baseline_option_id?: string | null
  options: DecisionOption[]
  assumptions: Array<Record<string, unknown>>
  sensitivity_matrix?: Record<string, unknown> | null
  simulation_summary?: Record<string, unknown> | null
  evidence_refs: Array<Record<string, unknown>>
  missing_inputs: Array<Record<string, unknown>>
  refusal_reason?: string | null
  contention_warnings: Array<Record<string, unknown>>
  hitl_required: boolean
  required_approver_role: string
  rollback_or_followup: string
  as_of_timestamp: string
  valid_until: string
  fact_fingerprint: string
  shadow_mode: boolean
  preflight_checks: Array<{ item: number; code: string; passed: boolean; message: string }>
  stage_trace: Array<Record<string, unknown>>
  ui_schema: Record<string, unknown>
  created_at: string
}

export interface DecisionMethodDescriptor {
  method_id: string
  version: string
  decision_domain: string
  label: string
  description: string
  execution_engine: string
  default_autonomy_level: AutonomyLevel
  default_ttl_seconds: number
  fact_schema: Record<string, unknown>
  policy_schema: Record<string, unknown>
  tunable_params: Array<Record<string, unknown>>
  stress_distributions: Array<Record<string, unknown>>
  golden_cases: Array<Record<string, unknown>>
  ui_schema: Record<string, unknown>
}

export interface DecisionPolicyVersion {
  policy_version: string
  method_id: string
  policy_overrides: Record<string, unknown>
  assumptions_override: Record<string, unknown>
  published_by: string
  published_at: string
  note: string
  source_replay_id?: string | null
  active: boolean
  rolled_back_from?: string | null
}

export interface FactGroundingResult {
  facts: Record<string, unknown>
  fact_timestamps: Record<string, string>
  evidence_refs: Array<Record<string, unknown>>
  ontology_hard_constraints: string[]
  ontology_freshness_ttl?: number | null
  unresolved_refs: Array<{ ref: string; reason: string }>
  grounded_count: number
}

export interface PlatformJobItem {
  job_id: string
  kind: string
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  owner?: string | null
  visibility?: 'private' | 'shared'
  dedupe_key?: string | null
  href: string
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  source_id?: string | null
  meta: Record<string, unknown>
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  updated_at: string
}

export interface BackgroundTaskSummaryItem {
  id: string
  source: string
  category: string
  kind: string
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  href: string
  cancellable: boolean
  cancel_endpoint?: string | null
}

export interface DecisionJobItem {
  job_id: string
  kind: 'evaluate' | 'replay' | 'trigger_fire'
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  owner?: string | null
  stream_session_id: string
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  decision_id?: string | null
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  updated_at: string
}

export class HarnessApiError extends Error {
  readonly status: number
  readonly code?: string
  readonly detail: string
  readonly body?: unknown

  constructor(status: number, detail: string, opts?: { code?: string; body?: unknown }) {
    super(`HTTP ${status}: ${detail}`)
    this.name = 'HarnessApiError'
    this.status = status
    this.detail = detail
    this.code = opts?.code
    this.body = opts?.body
  }
}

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
  status: 'equivalent_proven' | 'caliber_direct' | 'related_caliber' | 'ad_hoc_reasoning' | 'divergent'
  metric_key?: string | null
  metric_name?: string | null
  compiled_sql?: string | null
  diffs: Array<{ aspect: string; text: string; query?: unknown; caliber?: unknown }>
  summary: string
}

export interface EvidenceEntry {
  kind: 'query' | 'analysis' | 'metric' | 'knowledge' | 'attribution_tree' | 'tool'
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
    dialect?: string
    primary_alias?: string
    blind_alias?: string
    primary_sql?: string
    blind_sql?: string
    sql_equivalent?: boolean
    values_equal?: boolean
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

export interface HarnessToolDescriptor {
  name: string
  description: string
  category: string
  source: 'builtin' | 'analysis' | 'custom' | 'http' | 'plugin'
  parameters: Record<string, unknown>
  record_evidence?: boolean
  metadata?: Record<string, unknown>
}

export interface WebhookItem {
  id: string
  url: string
  events: string[]
  has_secret: boolean
  enabled: boolean
  allow_private: boolean
  description: string
  created_at: string
  updated_at: string
}

export interface WebhookDelivery {
  id: string
  webhook_id: string
  event_type: string
  session_id: string
  url: string
  ok: boolean
  status_code?: number | null
  attempts: number
  latency_ms: number
  error?: string | null
  created_at: string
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
  tools_count?: number
  webhooks_count?: number
  protocols?: Record<string, string>
}

export interface HarnessClientOptions {
  baseUrl?: string
  /** Optional AgentLab Access Key (`agl_...`) or standalone Harness Bearer token */
  apiKey?: string
  headers?: Record<string, string>
  fetchImpl?: typeof fetch
  timeoutMs?: number
  maxRetries?: number
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

export function createHarnessClient(options: HarnessClientOptions = {}) {
  const baseUrl = (options.baseUrl ?? '').replace(/\/$/, '')
  const fetchFn = options.fetchImpl ?? fetch
  const timeoutMs = options.timeoutMs ?? 180_000
  const maxRetries = Math.max(0, options.maxRetries ?? 2)
  const baseHeaders: Record<string, string> = {
    'X-AgentLab-Request': '1',
    ...(options.apiKey ? { Authorization: `Bearer ${options.apiKey}` } : {}),
    ...(options.headers ?? {}),
  }

  async function rawRequest(path: string, init: RequestInit = {}): Promise<Response> {
    const method = (init.method ?? 'GET').toUpperCase()
    const mergedHdrs = {
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      ...baseHeaders,
      ...((init.headers as Record<string, string>) ?? {}),
    }
    const hasIdem = Object.keys(mergedHdrs).some((k) => k.toLowerCase() === 'idempotency-key')
    const effectiveRetries = method === 'GET' || method === 'HEAD' || method === 'OPTIONS' || hasIdem ? maxRetries : 0
    let attempt = 0
    while (true) {
      const controller = init.signal ? undefined : new AbortController()
      const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : undefined
      try {
        const res = await fetchFn(`${baseUrl}${path}`, {
          ...init,
          ...(options.apiKey ? {} : { credentials: 'same-origin' as RequestCredentials }),
          signal: init.signal ?? controller?.signal,
          headers: mergedHdrs,
        })
        if ((res.status === 429 || res.status === 502 || res.status === 503 || res.status === 504) && attempt < effectiveRetries) {
          const retryAfter = Number(res.headers.get('retry-after'))
          const waitMs = Number.isFinite(retryAfter) && retryAfter > 0 ? Math.min(retryAfter * 1000, 5000) : Math.min(300 * 2 ** attempt, 3000)
          attempt += 1
          await sleep(waitMs)
          continue
        }
        if (!res.ok) {
          let detail = `${res.status} ${res.statusText}`
          let code: string | undefined
          let body: unknown
          try {
            body = await res.json()
            if (body && typeof body === 'object') {
              const b = body as { detail?: string; message?: string; code?: string }
              detail = b.detail || b.message || detail
              code = b.code
            }
          } catch {
            // ignore JSON parse failure
          }
          throw new HarnessApiError(res.status, detail, { code, body })
        }
        return res
      } catch (err) {
        if (err instanceof HarnessApiError || init.signal?.aborted || controller?.signal.aborted || attempt >= effectiveRetries) {
          throw err
        }
        attempt += 1
        await sleep(Math.min(250 * 2 ** attempt, 2000))
      } finally {
        if (timer) clearTimeout(timer)
      }
    }
  }

  async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
    const res = await rawRequest(path, init)
    return (await res.json()) as T
  }

  async function requestText(path: string, init: RequestInit = {}): Promise<string> {
    const res = await rawRequest(path, init)
    return await res.text()
  }

  async function* parseSseStream(res: Response): AsyncGenerator<HarnessEvent, void, undefined> {
    if (!res.body) {
      throw new HarnessApiError(res.status, 'Stream body is empty')
    }
    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    while (true) {
      const { value, done } = await reader.read()
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true })
      const normalized = buffer.replace(/\r\n/g, '\n')
      const blocks = normalized.split('\n\n')
      buffer = done ? '' : (blocks.pop() ?? '')
      for (const block of blocks) {
        if (!block.trim()) continue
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
      if (done) break
    }
  }

  const sessions = {
    list: (limit = 50) =>
      requestJson<{ sessions: HarnessSessionSummary[] }>(`/api/harness/sessions?limit=${limit}`),
    create: (input: {
      title?: string
      mode?: HarnessMode
      model?: Record<string, unknown>
      permissions?: Record<string, string>
      workspace_dir?: string
    } = {}) =>
      requestJson<HarnessSession>('/api/harness/sessions', {
        method: 'POST',
        body: JSON.stringify(input),
      }),
    get: (sessionId: string) =>
      requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`),
    update: (
      sessionId: string,
      patch: { mode?: HarnessMode; title?: string; model?: Record<string, unknown>; permissions?: Record<string, string> },
    ) =>
      requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`, {
        method: 'PATCH',
        body: JSON.stringify(patch),
      }),
    delete: (sessionId: string) =>
      requestJson<{ deleted: boolean; session_id: string }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}`, {
        method: 'DELETE',
      }),
    fork: (sessionId: string, title?: string) =>
      requestJson<HarnessSession>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/fork`, {
        method: 'POST',
        body: JSON.stringify({ title }),
      }),
    cancel: (sessionId: string) =>
      requestJson<{ session_id: string; cancelled: boolean }>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/cancel`, {
        method: 'POST',
      }),
    compact: (sessionId: string, keepRecent = 4) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/compact`, {
        method: 'POST',
        body: JSON.stringify({ keep_recent: keepRecent }),
      }),
    export: (sessionId: string) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/export`),
    import: (archive: Record<string, unknown>, preserveId = false) =>
      requestJson<HarnessSession>('/api/harness/sessions/import', {
        method: 'POST',
        body: JSON.stringify({ ...archive, preserve_id: preserveId }),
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
      const res = await rawRequest(`/api/harness/sessions/${encodeURIComponent(sessionId)}/turns`, {
        method: 'POST',
        signal: opts.signal,
        body: JSON.stringify({
          prompt,
          mode: opts.mode,
          stream: true,
          interactive_permissions: opts.interactivePermissions ?? true,
        }),
      })
      yield* parseSseStream(res)
    },
    events: (sessionId: string, afterSeq = 0) =>
      requestJson<{ session_id: string; events: HarnessEvent[] }>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/events?after_seq=${afterSeq}&follow=false`,
      ),
    async *streamEvents(
      sessionId: string,
      opts: { afterSeq?: number; signal?: AbortSignal } = {},
    ): AsyncGenerator<HarnessEvent, void, undefined> {
      const res = await rawRequest(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/events?after_seq=${opts.afterSeq ?? 0}&follow=true`,
        { signal: opts.signal },
      )
      yield* parseSseStream(res)
    },
    query: (sessionId: string, body: { datasource: string; sql: string; direct_metric_key?: string }) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/query`, {
        method: 'POST',
        body: JSON.stringify(body),
      }),
    invokeTool: (
      sessionId: string,
      toolName: string,
      argumentsObj: Record<string, unknown> = {},
      interactivePermissions = false,
    ) =>
      requestJson<Record<string, unknown>>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/tools/${encodeURIComponent(toolName)}`,
        {
          method: 'POST',
          body: JSON.stringify({ arguments: argumentsObj, interactive_permissions: interactivePermissions }),
        },
      ),
    replyPermission: (sessionId: string, requestId: string, decision: PermissionDecision, note = '') =>
      requestJson<PermissionRequest>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/permissions/${encodeURIComponent(requestId)}`,
        {
          method: 'POST',
          body: JSON.stringify({ decision, note }),
        },
      ),
    listEvidence: (sessionId: string) =>
      requestJson<{ session_id: string; count: number; entries: Record<string, EvidenceEntry> }>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/evidence`,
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
    triggerSubagent: (sessionId: string, subagentName: string, task?: string, opts: { background?: boolean } = {}) =>
      requestJson<HarnessTurn | PlatformJobItem>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/subagents/${encodeURIComponent(subagentName)}${opts.background ? '?background=true' : ''}`,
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
      opts: { background?: boolean } = {},
    ) =>
      requestJson<HarnessTurn | PlatformJobItem>(
        `/api/harness/sessions/${encodeURIComponent(sessionId)}/attribute${opts.background ? '?background=true' : ''}`,
        {
          method: 'POST',
          body: JSON.stringify(body),
        },
      ),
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
    bundleHtml: (sessionId: string) =>
      requestText(`/api/harness/sessions/${encodeURIComponent(sessionId)}/bundle.html`),
    proof: (sessionId: string) =>
      requestJson<Record<string, unknown>>(`/api/harness/sessions/${encodeURIComponent(sessionId)}/proof.json`),
    bundleUrl: (sessionId: string) => `${baseUrl}/api/harness/sessions/${encodeURIComponent(sessionId)}/bundle.html`,
    proofUrl: (sessionId: string) => `${baseUrl}/api/harness/sessions/${encodeURIComponent(sessionId)}/proof.json`,
  }

  return {
    status: () => requestJson<HarnessStatus>('/api/harness/status'),
    capabilities: () => requestJson<Record<string, unknown>>('/api/harness/capabilities'),

    async ask(
      prompt: string,
      opts: { sessionId?: string; mode?: HarnessMode; title?: string } = {},
    ): Promise<HarnessTurn & { session_id: string }> {
      let sid = opts.sessionId
      if (!sid) {
        const created = await sessions.create({ title: opts.title, mode: opts.mode ?? 'governed' })
        sid = created.id
      }
      const turn = await sessions.runTurn(sid, prompt, opts.mode)
      return { ...turn, session_id: sid }
    },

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

    sessions,

    tools: {
      list: () => requestJson<{ count: number; tools: HarnessToolDescriptor[] }>('/api/harness/tools'),
    },

    permissions: {
      list: (opts: { sessionId?: string; status?: 'pending' | 'all'; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.sessionId) qs.set('session_id', opts.sessionId)
        if (opts.status) qs.set('status', opts.status)
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; permissions: PermissionRequest[] }>(`/api/harness/permissions${suffix}`)
      },
    },

    datasources: {
      list: () => requestJson<{ count: number; datasources: Array<Record<string, unknown>> }>('/api/harness/datasources'),
      create: (
        body: {
          name: string
          kind?: string
          database?: string
          host?: string
          port?: number
          username?: string
          password?: string
          description?: string
          readonly?: boolean
          mask_columns?: string[]
          introspect?: boolean
        },
        opts: { backgroundIntrospect?: boolean } = {},
      ) =>
        requestJson<Record<string, unknown>>(
          `/api/harness/datasources${opts.backgroundIntrospect ? '?background_introspect=true' : ''}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
    },

    calibers: {
      list: () =>
        requestJson<{ metrics: Array<Record<string, unknown>>; caliber_workflows: Array<Record<string, unknown>> }>(
          '/api/harness/calibers',
        ),
      prove: (body: { sql: string; datasource?: string; metric_key?: string }) =>
        requestJson<Record<string, unknown>>('/api/harness/calibers/prove', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      export: (format: 'osi' | 'metricflow_yaml' = 'osi') =>
        format === 'metricflow_yaml'
          ? requestText(`/api/harness/calibers/export?format=${format}`)
          : requestJson<Record<string, unknown>>(`/api/harness/calibers/export?format=${format}`),
    },

    workflows: {
      list: (limit = 50) =>
        requestJson<{ count: number; workflows: Array<Record<string, unknown>> }>(`/api/harness/workflows?limit=${limit}`),
      lint: (workflowId: string, level: 'published' | 'governed' = 'governed') =>
        requestJson<Record<string, unknown>>(`/api/harness/workflows/${encodeURIComponent(workflowId)}/lint`, {
          method: 'POST',
          body: JSON.stringify({ level }),
        }),
      run: (workflowId: string, body: { inputs?: Record<string, unknown>; run_class?: 'formal' | 'exploratory' } = {}) =>
        requestJson<Record<string, unknown>>(`/api/harness/workflows/${encodeURIComponent(workflowId)}/run`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
    },

    webhooks: {
      list: () => requestJson<{ count: number; webhooks: WebhookItem[] }>('/api/harness/webhooks'),
      register: (body: {
        url: string
        events?: string[]
        secret?: string
        enabled?: boolean
        allow_private?: boolean
        description?: string
      }) =>
        requestJson<WebhookItem>('/api/harness/webhooks', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      delete: (webhookId: string) =>
        requestJson<{ deleted: boolean; id: string }>(`/api/harness/webhooks/${encodeURIComponent(webhookId)}`, {
          method: 'DELETE',
        }),
      deliveries: (webhookId: string, limit = 50) =>
        requestJson<{ webhook_id: string; count: number; deliveries: WebhookDelivery[] }>(
          `/api/harness/webhooks/${encodeURIComponent(webhookId)}/deliveries?limit=${limit}`,
        ),
    },

    runs: {
      verify: (runId: string) =>
        requestJson<Record<string, unknown>>(`/api/harness/runs/${encodeURIComponent(runId)}/verify`),
      proof: (runId: string) =>
        requestJson<Record<string, unknown>>(`/api/harness/runs/${encodeURIComponent(runId)}/proof.json`),
      bundleHtml: (runId: string) =>
        requestText(`/api/harness/runs/${encodeURIComponent(runId)}/bundle.html`),
      bundleUrl: (runId: string) => `${baseUrl}/api/harness/runs/${encodeURIComponent(runId)}/bundle.html`,
      proofUrl: (runId: string) => `${baseUrl}/api/harness/runs/${encodeURIComponent(runId)}/proof.json`,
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
      discover: (
        body: { datasource?: string; source_ids?: string[]; note?: string; use_llm?: boolean; dry_run?: boolean } = {},
        opts: { background?: boolean } = {},
      ) =>
        requestJson<Record<string, unknown>>(
          `/api/harness/ontology/discover${opts.background ? '?background=true' : ''}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      review: (body: {
        subject_kind: 'entity' | 'metric'
        subject_key: string
        target_kind: 'binding' | 'caliber_param' | 'relation' | 'event_binding' | 'action_binding' | 'constraint_rule' | 'link'
        item_id: string
        status: 'confirmed' | 'verified' | 'rejected'
        reason?: string
      }) =>
        requestJson<Record<string, unknown>>('/api/harness/ontology/review', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
    },

    openai: {
      models: () => requestJson<{ object: 'list'; data: Array<{ id: string; object: string; owned_by: string }> }>('/api/v1/models'),
      chatCompletions: (body: {
        model?: string
        messages: Array<{ role: string; content: string }>
        session_id?: string
        temperature?: number
        max_tokens?: number
        metadata?: Record<string, unknown>
      }) =>
        requestJson<Record<string, unknown>>('/api/v1/chat/completions', {
          method: 'POST',
          body: JSON.stringify({ model: 'agentlab-harness-governed', stream: false, ...body }),
        }),
    },

    jobs: {
      summary: (opts: { activeOnly?: boolean; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.activeOnly !== undefined) qs.set('active_only', String(opts.activeOnly))
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; active_count: number; items: BackgroundTaskSummaryItem[] }>(`/api/jobs/summary${suffix}`)
      },
      list: (opts: { activeOnly?: boolean; kind?: string; dedupeKey?: string; includeResult?: boolean; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.activeOnly !== undefined) qs.set('active_only', String(opts.activeOnly))
        if (opts.kind) qs.set('kind', opts.kind)
        if (opts.dedupeKey) qs.set('dedupe_key', opts.dedupeKey)
        if (opts.includeResult !== undefined) qs.set('include_result', String(opts.includeResult))
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; active_count: number; jobs: PlatformJobItem[] }>(`/api/jobs${suffix}`)
      },
      get: (jobId: string) => requestJson<PlatformJobItem>(`/api/jobs/${encodeURIComponent(jobId)}`),
      cancel: (jobId: string) =>
        requestJson<PlatformJobItem>(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
      async *streamEvents(
        jobId: string,
        opts: { afterSeq?: number; signal?: AbortSignal } = {},
      ): AsyncGenerator<HarnessEvent, void, undefined> {
        const res = await rawRequest(
          `/api/jobs/${encodeURIComponent(jobId)}/events?after_seq=${opts.afterSeq ?? 0}`,
          { signal: opts.signal },
        )
        yield* parseSseStream(res)
      },
    },

    decisions: {
      methods: (domain?: string) =>
        requestJson<{ count: number; methods: DecisionMethodDescriptor[] }>(
          domain ? `/api/harness/decision-methods?domain=${encodeURIComponent(domain)}` : '/api/harness/decision-methods',
        ),
      blueprints: {
        list: (opts: { status?: string; industry?: string } = {}) => {
          const qs = new URLSearchParams()
          if (opts.status) qs.set('status', opts.status)
          if (opts.industry) qs.set('industry', opts.industry)
          const suffix = qs.toString() ? `?${qs.toString()}` : ''
          return requestJson<{ count: number; blueprints: Array<Record<string, unknown>> }>(
            `/api/harness/decision-blueprints${suffix}`,
          )
        },
        create: (spec: Record<string, unknown>) =>
          requestJson<Record<string, unknown>>('/api/harness/decision-blueprints', {
            method: 'POST',
            body: JSON.stringify(spec),
          }),
        delete: (blueprintId: string) =>
          requestJson<{ ok: boolean; blueprint_id: string }>(
            `/api/harness/decision-blueprints/${encodeURIComponent(blueprintId)}`,
            { method: 'DELETE' },
          ),
      },
      solidifyBlueprint: (
        decisionId: string,
        body: { name?: string; industry?: string; description?: string } = {},
      ) =>
        requestJson<{ ok: boolean; blueprint: Record<string, unknown> }>(
          `/api/harness/decisions/${encodeURIComponent(decisionId)}/solidify-blueprint`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      draft: (body: {
        mode?: 'problem' | 'data' | 'turn'
        problem?: string
        datasource?: string
        table?: string
        metric_keys?: string[]
        entity_keys?: string[]
        turn_id?: string
        mc_trials?: number
        use_llm?: boolean
        blueprint_id?: string
        force_draft?: boolean
      }) =>
        requestJson<Record<string, unknown>>('/api/harness/decisions/draft', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      groundingCatalog: (turnId?: string) =>
        requestJson<Record<string, unknown>>(
          turnId
            ? `/api/harness/decisions/grounding-catalog?turn_id=${encodeURIComponent(turnId)}`
            : '/api/harness/decisions/grounding-catalog',
        ),
      groundFacts: (body: { context_refs?: string[]; fact_bindings?: Record<string, string> }) =>
        requestJson<FactGroundingResult>('/api/harness/decisions/ground-facts', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      evaluate: (body: Record<string, unknown>) =>
        requestJson<DecisionOutput>('/api/harness/decisions', {
          method: 'POST',
          body: JSON.stringify({ ...body, stream: false }),
        }),
      async *streamEvaluate(
        body: Record<string, unknown>,
        opts: { signal?: AbortSignal } = {},
      ): AsyncGenerator<HarnessEvent, void, undefined> {
        const res = await rawRequest('/api/harness/decisions', {
          method: 'POST',
          signal: opts.signal,
          body: JSON.stringify({ ...body, stream: true }),
        })
        yield* parseSseStream(res)
      },
      get: (decisionId: string) =>
        requestJson<Record<string, unknown>>(`/api/harness/decisions/${encodeURIComponent(decisionId)}`),
      simulate: (
        decisionId: string,
        body: {
          assumptions_override?: Record<string, unknown>
          policy_overrides?: Record<string, unknown>
          hard_constraints?: string[]
          simulation_config?: Record<string, unknown>
          facts_override?: Record<string, unknown>
        } = {},
        opts: { background?: boolean } = {},
      ) =>
        requestJson<DecisionOutput | PlatformJobItem>(
          `/api/harness/decisions/${encodeURIComponent(decisionId)}/simulate${opts.background ? '?background=true' : ''}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      execute: (
        decisionId: string,
        body: {
          option_id?: string
          actor?: string
          approved?: boolean
          override_reason_code?: OverrideReasonCode
          override_note?: string
          live_facts?: Record<string, unknown>
          auto_refresh_facts?: boolean
          acknowledge_stale_diff?: boolean
          acknowledge_contention?: boolean
          approval_policy?: 'any' | 'all' | 'quorum'
          approvers?: string[]
          shadow?: boolean
          environment?: 'simulated' | 'test' | 'prod'
          idempotency_key?: string
        } = {},
      ) =>
        requestJson<Record<string, unknown>>(`/api/harness/decisions/${encodeURIComponent(decisionId)}/execute`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      rollback: (
        decisionId: string,
        body: { actor?: string; reason?: string; environment?: 'simulated' | 'test' | 'prod' } = {},
      ) =>
        requestJson<Record<string, unknown>>(`/api/harness/decisions/${encodeURIComponent(decisionId)}/rollback`, {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      replay: (body: {
        method_id?: string
        decision_domain?: string
        target_method_id?: string
        policy_overrides?: Record<string, unknown>
        assumptions_override?: Record<string, unknown>
        hard_constraints_override?: string[]
        limit?: number
      } = {}) =>
        requestJson<Record<string, unknown>>('/api/harness/decisions/replay', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      logs: (opts: { methodId?: string; decisionDomain?: string; status?: DecisionStatus; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.methodId) qs.set('method_id', opts.methodId)
        if (opts.decisionDomain) qs.set('decision_domain', opts.decisionDomain)
        if (opts.status) qs.set('status', opts.status)
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; logs: Array<Record<string, unknown>> }>(`/api/harness/decision-logs${suffix}`)
      },
      recordOutcome: (
        decisionId: string,
        body: { actual_metrics: Record<string, number>; observed_at?: string; notes?: string; actor?: string },
        driftThreshold = 0.1,
      ) =>
        requestJson<Record<string, unknown>>(
          `/api/harness/decision-logs/${encodeURIComponent(decisionId)}/outcome?drift_threshold=${driftThreshold}`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      calibration: (methodId?: string) =>
        requestJson<Record<string, unknown>>(
          methodId
            ? `/api/harness/decision-logs/calibration?method_id=${encodeURIComponent(methodId)}`
            : '/api/harness/decision-logs/calibration',
        ),
      reviewCalibration: (proposalId: string, body: { status: 'accepted' | 'dismissed'; note?: string }) =>
        requestJson<Record<string, unknown>>(
          `/api/harness/decision-logs/calibration/${encodeURIComponent(proposalId)}/review`,
          {
            method: 'POST',
            body: JSON.stringify(body),
          },
        ),
      listPolicies: (methodId?: string) =>
        requestJson<{ count: number; policies: DecisionPolicyVersion[] }>(
          methodId
            ? `/api/harness/decision-policies?method_id=${encodeURIComponent(methodId)}`
            : '/api/harness/decision-policies',
        ),
      publishPolicy: (body: {
        method_id: string
        policy_overrides?: Record<string, unknown>
        assumptions_override?: Record<string, unknown>
        note?: string
        source_replay_id?: string | null
      }) =>
        requestJson<DecisionPolicyVersion>('/api/harness/decision-policies', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      rollbackPolicy: (methodId: string, policyVersion: string) =>
        requestJson<DecisionPolicyVersion>(
          `/api/harness/decision-policies/${encodeURIComponent(methodId)}/rollback`,
          {
            method: 'POST',
            body: JSON.stringify({ policy_version: policyVersion }),
          },
        ),
      verifyGolden: (methodId: string) =>
        requestJson<Record<string, unknown>>(
          `/api/harness/decision-methods/${encodeURIComponent(methodId)}/verify-golden`,
          { method: 'POST' },
        ),
      createJob: (body: {
        kind: 'evaluate' | 'replay' | 'trigger_fire'
        request?: Record<string, unknown>
        replay?: Record<string, unknown>
        event_type?: string
        payload?: Record<string, unknown>
      }) =>
        requestJson<DecisionJobItem>('/api/harness/decision-jobs', {
          method: 'POST',
          body: JSON.stringify(body),
        }),
      listJobs: (opts: { activeOnly?: boolean; kind?: 'evaluate' | 'replay' | 'trigger_fire'; limit?: number } = {}) => {
        const qs = new URLSearchParams()
        if (opts.activeOnly !== undefined) qs.set('active_only', String(opts.activeOnly))
        if (opts.kind) qs.set('kind', opts.kind)
        if (opts.limit) qs.set('limit', String(opts.limit))
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; active_count: number; jobs: DecisionJobItem[] }>(`/api/harness/decision-jobs${suffix}`)
      },
      getJob: (jobId: string) =>
        requestJson<DecisionJobItem>(`/api/harness/decision-jobs/${encodeURIComponent(jobId)}`),
      cancelJob: (jobId: string) =>
        requestJson<DecisionJobItem>(`/api/harness/decision-jobs/${encodeURIComponent(jobId)}/cancel`, {
          method: 'POST',
        }),
      async *streamJobEvents(
        jobId: string,
        opts: { afterSeq?: number; signal?: AbortSignal } = {},
      ): AsyncGenerator<HarnessEvent, void, undefined> {
        const res = await rawRequest(
          `/api/harness/decision-jobs/${encodeURIComponent(jobId)}/events?after_seq=${opts.afterSeq ?? 0}`,
          { signal: opts.signal },
        )
        yield* parseSseStream(res)
      },
      reservations: (opts: { activeOnly?: boolean; resourceKey?: string; decisionId?: string } = {}) => {
        const qs = new URLSearchParams()
        if (opts.activeOnly !== undefined) qs.set('active_only', String(opts.activeOnly))
        if (opts.resourceKey) qs.set('resource_key', opts.resourceKey)
        if (opts.decisionId) qs.set('decision_id', opts.decisionId)
        const suffix = qs.toString() ? `?${qs.toString()}` : ''
        return requestJson<{ count: number; reservations: Array<Record<string, unknown>> }>(
          `/api/harness/decision-reservations${suffix}`,
        )
      },
      listTriggers: (eventType?: string) =>
        requestJson<{ count: number; triggers: Array<Record<string, unknown>> }>(
          eventType
            ? `/api/harness/decision-triggers?event_type=${encodeURIComponent(eventType)}`
            : '/api/harness/decision-triggers',
        ),
      registerTrigger: (spec: Record<string, unknown>) =>
        requestJson<Record<string, unknown>>('/api/harness/decision-triggers', {
          method: 'POST',
          body: JSON.stringify(spec),
        }),
      deleteTrigger: (triggerId: string) =>
        requestJson<{ deleted: boolean; id: string }>(
          `/api/harness/decision-triggers/${encodeURIComponent(triggerId)}`,
          { method: 'DELETE' },
        ),
      fireEvent: (eventType: string, payload: Record<string, unknown>) =>
        requestJson<Record<string, unknown>>('/api/harness/decision-triggers/fire', {
          method: 'POST',
          body: JSON.stringify({ event_type: eventType, payload }),
        }),
    },
  }
}

export type HarnessClient = ReturnType<typeof createHarnessClient>
