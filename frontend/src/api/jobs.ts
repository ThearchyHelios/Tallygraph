/**
 * 全平台统一后台作业客户端（/api/jobs）。
 *
 * 覆盖所有已迁入后台解耦执行的长耗时作业：本体拓扑发现、问数据归因/复核、审批质询、
 * 表格配方 AI 起草、API 数据源分页同步、报告证据按需评审、蓝图关节批量填充、知识库处理/重建等。
 */
import { BASE, NETWORK_MESSAGE, actorHeader, failure, get, parseBody, post, report } from './http'

export type PlatformJobStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'

export interface PlatformJob {
  job_id: string
  kind: string
  title: string
  status: PlatformJobStatus
  owner?: string | null
  dedupe_key?: string | null
  href: string
  phase: string
  progress_pct: number
  done_items: number
  total_items: number
  source_id?: string | null
  meta?: Record<string, unknown>
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  updated_at?: string
}

export interface PlatformJobStreamEvent {
  event: string
  data: Record<string, unknown>
}

export const TERMINAL_JOB_STATUSES: ReadonlySet<string> = new Set([
  'succeeded',
  'failed',
  'cancelled',
  'interrupted',
])

export function isJobActive(status?: string | null): boolean {
  return status === 'queued' || status === 'running'
}

export function streamPlatformJobEvents(
  jobId: string,
  afterSeq: number,
  onEvent: (ev: PlatformJobStreamEvent) => void,
  onEnd: (end: { job?: PlatformJob; error?: string; aborted?: boolean }) => void,
): () => void {
  const controller = new AbortController()
  const path = `/jobs/${encodeURIComponent(jobId)}/events?after_seq=${Math.max(0, Math.floor(afterSeq))}`
  let latestJob: PlatformJob | undefined
  let streamError: string | undefined
  let currentEvent = 'message'
  let dataLines: string[] = []

  const flush = () => {
    if (dataLines.length === 0) return
    const raw = dataLines.join('\n').trim()
    dataLines = []
    if (!raw) return
    try {
      const parsed = parseBody(raw) as Record<string, unknown> | null
      if (parsed && typeof parsed === 'object') {
        const inner = (parsed.data && typeof parsed.data === 'object' ? parsed.data : parsed) as Record<string, unknown>
        if (inner.job && typeof inner.job === 'object') {
          latestJob = inner.job as unknown as PlatformJob
        }
        if (currentEvent === 'job.failed' && typeof inner.error === 'string') {
          streamError = inner.error
        }
        onEvent({ event: currentEvent, data: parsed })
      }
    } catch {
      /* 忽略非 JSON 心跳 */
    }
    currentEvent = 'message'
  }

  void (async () => {
    try {
      const res = await fetch(BASE + path, {
        method: 'GET',
        headers: { Accept: 'text/event-stream', ...actorHeader() },
        signal: controller.signal,
      })
      if (!res.ok || !res.body) {
        const err = failure(res.status, res.statusText, await res.text().catch(() => ''), path)
        onEnd({ error: err.kind === 'network' ? NETWORK_MESSAGE : err.message })
        return
      }
      report(true)
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let idx: number
        while ((idx = buffer.indexOf('\n')) >= 0) {
          const line = buffer.slice(0, idx).replace(/\r$/, '')
          buffer = buffer.slice(idx + 1)
          if (line === '') flush()
          else if (line.startsWith('event:')) currentEvent = line.slice(6).trim() || 'message'
          else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
        }
      }
      buffer += decoder.decode()
      if (buffer.trim()) {
        for (const line of buffer.split('\n')) {
          const clean = line.replace(/\r$/, '')
          if (clean.startsWith('event:')) currentEvent = clean.slice(6).trim() || 'message'
          else if (clean.startsWith('data:')) dataLines.push(clean.slice(5).trimStart())
        }
      }
      flush()
      onEnd({ job: latestJob, error: streamError })
    } catch (err) {
      if (controller.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
        onEnd({ aborted: true })
        return
      }
      onEnd({ error: NETWORK_MESSAGE })
    }
  })()

  return () => controller.abort()
}

export interface BackgroundJobSummaryItem {
  id: string
  source: string
  category: string
  kind: string
  title: string
  status: PlatformJobStatus
  phase: string
  progress_pct: number
  done_items?: number
  total_items?: number
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  href: string
  cancellable: boolean
  cancel_endpoint?: string | null
  raw_platform_job?: PlatformJob
  raw_decision_job?: Record<string, unknown>
}

export const jobs = {
  summary: (opts: { activeOnly?: boolean; limit?: number } = {}) => {
    const qs = new URLSearchParams()
    if (opts.activeOnly) qs.set('active_only', 'true')
    if (opts.limit) qs.set('limit', String(opts.limit))
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ count: number; active_count: number; items: BackgroundJobSummaryItem[] }>(`/jobs/summary${suffix}`)
  },
  list: (opts: { activeOnly?: boolean; kind?: string; dedupeKey?: string; limit?: number; includeResult?: boolean } = {}) => {
    const qs = new URLSearchParams()
    if (opts.activeOnly) qs.set('active_only', 'true')
    if (opts.kind) qs.set('kind', opts.kind)
    if (opts.dedupeKey) qs.set('dedupe_key', opts.dedupeKey)
    if (opts.includeResult) qs.set('include_result', 'true')
    if (opts.limit) qs.set('limit', String(opts.limit))
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ count: number; active_count: number; jobs: PlatformJob[] }>(`/jobs${suffix}`)
  },
  get: (jobId: string) => get<PlatformJob>(`/jobs/${encodeURIComponent(jobId)}`),
  cancel: (jobId: string) => post<PlatformJob>(`/jobs/${encodeURIComponent(jobId)}/cancel`, {}),
  cancelByPath: (path: string) => post<Record<string, unknown>>(path.startsWith('/api/') ? path.slice(4) : path, {}),
  streamEvents: streamPlatformJobEvents,
}

/**
 * 订阅一个后台作业直至进入终态（成功则返回 result；断网自动回退轮询；组件卸载仅 detach 不取消服务端作业）。
 */
export function followPlatformJob<T = Record<string, unknown>>(
  initialJob: PlatformJob,
  opts: {
    onUpdate?: (job: PlatformJob) => void
    signal?: AbortSignal
  } = {},
): Promise<{ job: PlatformJob; result: T }> {
  opts.onUpdate?.(initialJob)
  if (TERMINAL_JOB_STATUSES.has(initialJob.status)) {
    if (initialJob.status === 'succeeded') {
      if (initialJob.result != null) {
        return Promise.resolve({ job: initialJob, result: initialJob.result as T })
      }
      return jobs.get(initialJob.job_id).then(
        (full) => {
          opts.onUpdate?.(full)
          return { job: full, result: (full.result ?? {}) as T }
        },
        () => ({ job: initialJob, result: (initialJob.result ?? {}) as T }),
      )
    }
    return Promise.reject(new Error(initialJob.error || initialJob.phase || '后台任务未完成'))
  }

  return new Promise((resolve, reject) => {
    let settled = false
    let fetchingFinal = false
    let pollTimer: number | null = null
    let detach: (() => void) | null = null

    const cleanup = () => {
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer)
        pollTimer = null
      }
      if (opts.signal) opts.signal.removeEventListener('abort', onAbort)
      detach?.()
    }

    const finish = (finalJob: PlatformJob) => {
      if (settled) return
      settled = true
      cleanup()
      opts.onUpdate?.(finalJob)
      if (finalJob.status === 'succeeded') {
        resolve({ job: finalJob, result: (finalJob.result ?? {}) as T })
      } else {
        reject(new Error(finalJob.error || finalJob.phase || '后台任务未完成'))
      }
    }

    const settleTerminal = (termJob: PlatformJob) => {
      if (settled) return
      if (termJob.status === 'succeeded' && !termJob.result) {
        if (fetchingFinal) return
        fetchingFinal = true
        void jobs.get(termJob.job_id).then(finish, () => finish(termJob))
      } else {
        finish(termJob)
      }
    }

    const onAbort = () => {
      if (settled) return
      settled = true
      cleanup()
      reject(new DOMException('detached', 'AbortError'))
    }

    if (opts.signal) {
      if (opts.signal.aborted) {
        onAbort()
        return
      }
      opts.signal.addEventListener('abort', onAbort, { once: true })
    }

    const pollFallback = async () => {
      while (!settled) {
        try {
          const cur = await jobs.get(initialJob.job_id)
          if (settled) return
          opts.onUpdate?.(cur)
          if (TERMINAL_JOB_STATUSES.has(cur.status)) {
            finish(cur)
            return
          }
        } catch {
          /* 短暂网络波动继续重试 */
        }
        if (settled) return
        await new Promise<void>((r) => {
          pollTimer = window.setTimeout(() => {
            pollTimer = null
            r()
          }, 1500)
        })
      }
    }

    detach = streamPlatformJobEvents(
      initialJob.job_id,
      0,
      (ev) => {
        if (settled) return
        const inner = (ev.data.data && typeof ev.data.data === 'object' ? ev.data.data : ev.data) as Record<string, unknown>
        if (inner.job && typeof inner.job === 'object') {
          const j = inner.job as unknown as PlatformJob
          opts.onUpdate?.(j)
          if (TERMINAL_JOB_STATUSES.has(j.status)) {
            settleTerminal(j)
          }
        }
      },
      (end) => {
        if (settled || end.aborted || fetchingFinal) return
        if (end.job && TERMINAL_JOB_STATUSES.has(end.job.status)) {
          settleTerminal(end.job)
          return
        }
        void pollFallback()
      },
    )
  })
}
