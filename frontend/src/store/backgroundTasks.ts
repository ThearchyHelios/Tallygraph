/**
 * 全站后台任务中心状态库（store/backgroundTasks.ts）。
 *
 * 通过单次聚合端点 `GET /api/jobs/summary` 统一汇总全平台后台解耦任务：
 * 平台通用作业（含企业决策受管评估）、工作流运行、问数据后台轮次、业务本体发现、
 * 数据目录起草/剖析/探查、口径文档拆解/起草/重导入与题集评测。
 */
import { create } from 'zustand'
import { api } from '../api/client'
import type { BackgroundJobSummaryItem, PlatformJob } from '../api/jobs'

export interface BackgroundTaskItem {
  id: string
  category: 'decision' | 'platform' | 'ontology' | 'workflow' | 'chat' | 'data' | 'ledger' | 'eval'
  kind: string
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  phase: string
  progressPct: number
  doneItems?: number
  totalItems?: number
  createdAt: string
  startedAt?: string | null
  finishedAt?: string | null
  href: string
  cancellable: boolean
  cancelEndpoint?: string | null
  rawPlatformJob?: PlatformJob
}

interface BackgroundTasksState {
  tasks: BackgroundTaskItem[]
  platformJobs: PlatformJob[]
  activeCount: number
  loading: boolean
  popoverOpen: boolean
  lastFetchedAt: number | null
  setPopoverOpen: (open: boolean) => void
  togglePopover: () => void
  refresh: () => Promise<void>
  upsertPlatformJob: (job: PlatformJob) => void
  cancelTask: (item: BackgroundTaskItem) => Promise<void>
}

const isActive = (status: string) => status === 'queued' || status === 'running'

function sortTasks(list: BackgroundTaskItem[]): BackgroundTaskItem[] {
  return [...list].sort((a, b) => {
    const aAct = isActive(a.status) ? 1 : 0
    const bAct = isActive(b.status) ? 1 : 0
    if (aAct !== bAct) return bAct - aAct
    return String(b.createdAt || '').localeCompare(String(a.createdAt || ''))
  })
}

function mapSummaryItem(item: BackgroundJobSummaryItem): BackgroundTaskItem {
  const cat = (
    ['decision', 'platform', 'ontology', 'workflow', 'chat', 'data', 'ledger', 'eval'].includes(item.category)
      ? item.category
      : 'platform'
  ) as BackgroundTaskItem['category']
  return {
    id: item.id,
    category: cat,
    kind: item.kind,
    title: item.title || '后台任务',
    status: item.status,
    phase: item.phase || (isActive(item.status) ? '后台执行中…' : ''),
    progressPct: Math.max(0, Math.min(100, Number(item.progress_pct ?? 0))),
    doneItems: item.done_items,
    totalItems: item.total_items,
    createdAt: item.created_at,
    startedAt: item.started_at,
    finishedAt: item.finished_at,
    href: item.href || '/',
    cancellable: Boolean(item.cancellable && item.cancel_endpoint),
    cancelEndpoint: item.cancel_endpoint,
    rawPlatformJob: item.raw_platform_job,
  }
}

function mapPlatformJob(j: PlatformJob): BackgroundTaskItem {
  const kindStr = String(j.kind || '')
  const isDecision = kindStr.startsWith('decision')
  const resObj = j.result && typeof j.result === 'object' ? (j.result as Record<string, unknown>) : null
  const decisionId = resObj && typeof resObj.decision_id === 'string' ? String(resObj.decision_id) : null
  const wsObj = resObj && resObj.worksheet && typeof resObj.worksheet === 'object'
    ? (resObj.worksheet as Record<string, unknown>)
    : null
  const metaObj = j.meta && typeof j.meta === 'object' ? (j.meta as Record<string, unknown>) : null
  const metaWsId = metaObj && typeof metaObj.worksheet_id === 'string' ? String(metaObj.worksheet_id) : null
  const metaConvId = metaObj && typeof metaObj.conversation_id === 'string' ? String(metaObj.conversation_id) : null
  const metaTurnId = metaObj && typeof metaObj.turn_id === 'string' ? String(metaObj.turn_id) : null
  const worksheetId = (wsObj && typeof wsObj.worksheet_id === 'string' ? String(wsObj.worksheet_id) : null) || metaWsId
  const defaultTitle =
    kindStr === 'decision_worksheet_build'
      ? '假设推演工作表建模'
      : kindStr === 'turn_attribute'
        ? '问数据四步异动归因'
        : isDecision
          ? '受管决策评估'
          : '后台任务'
  const resolvedHref = decisionId
    ? `/decisions/${encodeURIComponent(decisionId)}`
    : worksheetId
      ? `/decisions/worksheets/${encodeURIComponent(worksheetId)}`
      : kindStr === 'turn_attribute' && metaConvId && metaTurnId
        ? `/chat/${encodeURIComponent(metaConvId)}?turn=${encodeURIComponent(metaTurnId)}&focus=attribution`
        : j.href || (isDecision ? '/decisions' : '/')
  return {
    id: j.job_id,
    category: isDecision ? 'decision' : 'platform',
    kind: j.kind,
    title: j.title || defaultTitle,
    status: j.status,
    phase: j.phase || (isActive(j.status) ? '后台执行中…' : ''),
    progressPct: Math.max(0, Math.min(100, Number(j.progress_pct ?? 0))),
    doneItems: j.done_items,
    totalItems: j.total_items,
    createdAt: j.created_at,
    startedAt: j.started_at,
    finishedAt: j.finished_at,
    href: resolvedHref,
    cancellable: isActive(j.status),
    cancelEndpoint: isActive(j.status) ? `/jobs/${encodeURIComponent(j.job_id)}/cancel` : null,
    rawPlatformJob: j,
  }
}

let inFlightRefresh: Promise<void> | null = null

export const useBackgroundTasks = create<BackgroundTasksState>((set, get) => ({
  tasks: [],
  platformJobs: [],
  activeCount: 0,
  loading: false,
  popoverOpen: false,
  lastFetchedAt: null,

  setPopoverOpen: (open) => set({ popoverOpen: open }),
  togglePopover: () => {
    const next = !get().popoverOpen
    set({ popoverOpen: next })
    if (next) void get().refresh()
  },

  refresh: async () => {
    if (inFlightRefresh) return inFlightRefresh
    inFlightRefresh = (async () => {
      set({ loading: get().lastFetchedAt === null })
      try {
        try {
          const sum = await api.jobs.summary({ limit: 40 })
          const tasks = sortTasks((sum.items ?? []).map(mapSummaryItem))
          const pJobs = tasks
            .map((t) => t.rawPlatformJob)
            .filter((x): x is PlatformJob => Boolean(x))
          set({
            tasks,
            platformJobs: pJobs,
            activeCount: Number(sum.active_count ?? tasks.filter((t) => isActive(t.status)).length),
            loading: false,
            lastFetchedAt: Date.now(),
          })
          return
        } catch {
          /* 兼容老服务端：回退到通用作业列表 */
        }
        const pRes = await api.jobs.list({ limit: 30 }).catch(() => ({ jobs: get().platformJobs }))
        const pJobs = pRes.jobs ?? []
        const tasks = sortTasks(pJobs.map(mapPlatformJob))
        set({
          platformJobs: pJobs,
          tasks,
          activeCount: tasks.filter((t) => isActive(t.status)).length,
          loading: false,
          lastFetchedAt: Date.now(),
        })
      } finally {
        inFlightRefresh = null
        set({ loading: false })
      }
    })()
    return inFlightRefresh
  },

  upsertPlatformJob: (job) => {
    const mapped = mapPlatformJob(job)
    const prev = get().platformJobs
    const exists = prev.some((x) => x.job_id === job.job_id)
    const nextJobs = exists ? prev.map((x) => (x.job_id === job.job_id ? job : x)) : [job, ...prev].slice(0, 30)
    const others = get().tasks.filter((t) => t.id !== mapped.id)
    const tasks = sortTasks([mapped, ...others])
    set({
      platformJobs: nextJobs,
      tasks,
      activeCount: tasks.filter((t) => isActive(t.status)).length,
    })
  },

  cancelTask: async (item) => {
    if (item.category === 'platform' || item.category === 'decision') {
      const updated = await api.jobs.cancel(item.id)
      get().upsertPlatformJob(updated)
      return
    }
    if (item.cancelEndpoint) {
      await api.jobs.cancelByPath(item.cancelEndpoint)
      await get().refresh()
      return
    }
    if (item.category === 'ontology') {
      const rawId = item.id.replace(/^ont_/, '')
      await api.ontology.cancelDiscoveryJob(rawId)
      await get().refresh()
    }
  },
}))
