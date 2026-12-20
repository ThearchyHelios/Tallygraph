/**
 * Full Harness 运行时接口（/api/harness/…），挂在 api.harness 上。
 *
 * 企业决策智能专用接口已迁至 `api/decisions.ts`（挂在 `api.decisions`）。
 */
import { dispositionName } from './bundle'
import { ApiError, BASE, NETWORK_MESSAGE, actorHeader, del, failure, get, post, report } from './http'

export type { OverrideReasonCode, UiMetricSpec as HarnessDecisionUiMetric } from './decisions'

export interface HarnessModeItem {
  name: string
  label: string
  description: string
}

export interface HarnessPermissionPending {
  id: string
  session_id: string
  turn_id: string
  category: string
  tool_name: string
  summary: string
  status: string
  decision?: string | null
  note?: string | null
  created_at?: string | null
  decided_at?: string | null
}

export interface HarnessSessionItem {
  id: string
  title?: string
  mode?: string
  status?: string
  owner?: string | null
  turns_count?: number
  evidence_count?: number
  created_at?: string
  updated_at?: string
}

export interface HarnessStatus {
  version: string
  workspace_root: string
  config_path: string | null
  modes: HarnessModeItem[]
  pending_permissions: HarnessPermissionPending[]
  sessions_count: number
  tools_count?: number
  webhooks_count?: number
  decision_methods_count?: number
  protocols?: Record<string, string>
}

export interface HarnessWebhookItem {
  id: string
  url: string
  events: string[]
  enabled: boolean
  allow_private: boolean
  has_secret: boolean
  description?: string
  created_at?: string
}

export interface HarnessWebhookDelivery {
  id: string
  webhook_id: string
  event_type: string
  session_id?: string
  url?: string
  ok: boolean
  status_code?: number | null
  attempts?: number
  latency_ms?: number
  error?: string | null
  created_at?: string | null
}

export interface HarnessRunVerifyResult {
  ok: boolean | null
  run_id: string
  artifacts_total?: number
  artifacts_corrupted?: string[]
  manifest?: Record<string, unknown>
}

export const harness = {
  status: () => get<HarnessStatus>('/harness/status'),
  initWorkspace: () => post<Record<string, unknown>>('/harness/workspace/init', {}),
  syncWorkspace: () =>
    post<{
      synced_datasources?: string[]
      imported_metrics?: number
      synced_catalog_tables?: number
      synced_entities?: number
      synced_workflows?: string[]
    }>('/harness/workspace/sync', {}),
  exportWorkspace: () =>
    post<{
      caliber_files?: string[]
      catalog_files?: string[]
      workflow_files?: string[]
    }>('/harness/workspace/export', {}),
  listSessions: (limit = 50) =>
    get<{ count?: number; sessions: HarnessSessionItem[] }>(`/harness/sessions?limit=${limit}`),
  deleteSession: (sessionId: string) => del(`/harness/sessions/${encodeURIComponent(sessionId)}`),
  listPermissions: (opts?: string | { sessionId?: string; status?: 'pending' | 'all'; limit?: number }) => {
    const qs = new URLSearchParams()
    if (typeof opts === 'string') {
      if (opts) qs.set('session_id', opts)
    } else if (opts) {
      if (opts.sessionId) qs.set('session_id', opts.sessionId)
      if (opts.status) qs.set('status', opts.status)
      if (opts.limit) qs.set('limit', String(opts.limit))
    }
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ count: number; permissions: HarnessPermissionPending[] }>(`/harness/permissions${suffix}`)
  },
  replyPermission: (sessionId: string, requestId: string, decision: 'once' | 'always' | 'reject', note = '') =>
    post<{ id: string; status: string }>(
      `/harness/sessions/${encodeURIComponent(sessionId)}/permissions/${encodeURIComponent(requestId)}`,
      { decision, note },
    ),
  listWebhooks: () => get<{ count: number; webhooks: HarnessWebhookItem[] }>('/harness/webhooks'),
  registerWebhook: (body: {
    url: string
    events?: string[]
    secret?: string
    allow_private?: boolean
    description?: string
  }) => post<HarnessWebhookItem>('/harness/webhooks', body),
  deleteWebhook: (id: string) => del(`/harness/webhooks/${encodeURIComponent(id)}`),
  listWebhookDeliveries: (webhookId: string, limit = 50) =>
    get<{ webhook_id: string; count: number; deliveries: HarnessWebhookDelivery[] }>(
      `/harness/webhooks/${encodeURIComponent(webhookId)}/deliveries?limit=${limit}`,
    ),
  verifyRun: (runId: string) => get<HarnessRunVerifyResult>(`/harness/runs/${encodeURIComponent(runId)}/verify`),
  runBundleUrl: (runId: string) => `${BASE}/harness/runs/${encodeURIComponent(runId)}/bundle.html`,
  downloadRunProof: async (runId: string): Promise<{ blob: Blob; name: string | null }> => {
    const path = `/harness/runs/${encodeURIComponent(runId)}/proof.json`
    let res: Response
    try {
      res = await fetch(BASE + path, { headers: actorHeader() })
    } catch (e: any) {
      const err = new ApiError(0, NETWORK_MESSAGE, { kind: 'network', raw: `${e?.name ?? 'Error'}: ${e?.message ?? e}` })
      report(false, err)
      throw err
    }
    if (!res.ok) throw failure(res.status, res.statusText, await res.text().catch(() => ''), path)
    report(true)
    return { blob: await res.blob(), name: dispositionName(res.headers.get('Content-Disposition')) }
  },
}
