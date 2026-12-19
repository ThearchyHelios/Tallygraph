/**
 * 全站后台任务中心状态库（store/backgroundTasks.ts）。
 *
 * 通过单次聚合端点 `GET /api/jobs/summary` 统一汇总全平台 12 类后台解耦任务：
 * 平台通用作业、企业决策评估/回放/触发、工作流运行、问数据后台轮次、业务本体发现、
 * 数据目录起草/剖析/探查、口径文档拆解/起草/重导入与题集评测。
 *
 * 同时支持提交瞬间的乐观插入（upsertPlatformJob / upsertDecisionJob）与快捷键开关（Alt+J）。
 */
import { create } from 'zustand'
import { api } from '../api/client'
import type { HarnessDecisionJob } from '../api/harness'
import type { BackgroundJobSummaryItem, PlatformJob } from '../api/jobs'
import { atLeast, useAuth } from './auth'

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
  rawDecisionJob?: HarnessDecisionJob
  rawPlatformJob?: PlatformJob
}

interface BackgroundTasksState {
  tasks: BackgroundTaskItem[]
  decisionJobs: HarnessDecisionJob[]
  platformJobs: PlatformJob[]
  activeCount: number
  loading: boolean
  popoverOpen: boolean
  lastFetchedAt: number | null
  setPopoverOpen: (open: boolean) => void
  togglePopover: () => void
  refresh: () => Promise<void>
  upsertDecisionJob: (job: HarnessDecisionJob) => void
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
    rawDecisionJob: item.raw_decision_job as unknown as HarnessDecisionJob | undefined,
  }
}

function mapDecisionJob(j: HarnessDecisionJob): BackgroundTaskItem {
  const href = j.kind === 'replay'
    ? `/decisions?tab=audit&replayJob=${encodeURIComponent(j.job_id)}`
    : j.decision_id
      ? `/decisions/${encodeURIComponent(j.decision_id)}`
      : '/decisions'
  return {
    id: j.job_id,
    category: 'decision',
    kind: j.kind,
    title: j.title || '企业决策后台任务',
    status: j.status,
    phase: j.phase || (isActive(j.status) ? '后台执行中…' : ''),
    progressPct: Math.max(0, Math.min(100, Number(j.progress_pct ?? 0))),
    doneItems: j.done_items,
    totalItems: j.total_items,
    createdAt: j.created_at,
    startedAt: j.started_at,
    finishedAt: j.finished_at,
    href,
    cancellable: isActive(j.status),
    cancelEndpoint: isActive(j.status) ? `/harness/decision-jobs/${encodeURIComponent(j.job_id)}/cancel` : null,
    rawDecisionJob: j,
  }
}

function mapPlatformJob(j: PlatformJob): BackgroundTaskItem {
  return {
    id: j.job_id,
    category: 'platform',
    kind: j.kind,
    title: j.title || '后台任务',
    status: j.status,
    phase: j.phase || (isActive(j.status) ? '后台执行中…' : ''),
    progressPct: Math.max(0, Math.min(100, Number(j.progress_pct ?? 0))),
    doneItems: j.done_items,
    totalItems: j.total_items,
    createdAt: j.created_at,
    startedAt: j.started_at,
    finishedAt: j.finished_at,
    href: j.href || '/',
    cancellable: isActive(j.status),
    cancelEndpoint: isActive(j.status) ? `/jobs/${encodeURIComponent(j.job_id)}/cancel` : null,
    rawPlatformJob: j,
  }
}

let inFlightRefresh: Promise<void> | null = null

export const useBackgroundTasks = create<BackgroundTasksState>((set, get) => ({
  tasks: [],
  decisionJobs: [],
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
          const dJobs = tasks
            .map((t) => t.rawDecisionJob)
            .filter((x): x is HarnessDecisionJob => Boolean(x))
          set({
            tasks,
            platformJobs: pJobs,
            decisionJobs: dJobs,
            activeCount: Number(sum.active_count ?? tasks.filter((t) => isActive(t.status)).length),
            loading: false,
            lastFetchedAt: Date.now(),
          })
          return
        } catch {
          // 兼容旧服务端：回退到分端点拉取
        }
        const isBuilder = atLeast(useAuth.getState().me, 'builder')
        const [pRes, dRes] = await Promise.allSettled([
          api.jobs.list({ limit: 30 }),
          isBuilder
            ? api.harness.listDecisionJobs({ limit: 20 })
            : Promise.resolve({ count: 0, active_count: 0, jobs: [] as HarnessDecisionJob[] }),
        ])
        const pJobs = pRes.status === 'fulfilled' ? (pRes.value.jobs ?? []) : get().platformJobs
        const dJobs = dRes.status === 'fulfilled' ? (dRes.value.jobs ?? []) : get().decisionJobs
        const tasks = sortTasks([...pJobs.map(mapPlatformJob), ...dJobs.map(mapDecisionJob)])
        set({
          platformJobs: pJobs,
          decisionJobs: dJobs,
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

  upsertDecisionJob: (job) => {
    const mapped = mapDecisionJob(job)
    const prev = get().decisionJobs
    const exists = prev.some((x) => x.job_id === job.job_id)
    const nextJobs = exists ? prev.map((x) => (x.job_id === job.job_id ? job : x)) : [job, ...prev].slice(0, 20)
    const others = get().tasks.filter((t) => t.id !== mapped.id)
    const tasks = sortTasks([mapped, ...others])
    set({
      decisionJobs: nextJobs,
      tasks,
      activeCount: tasks.filter((t) => isActive(t.status)).length,
    })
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
    if (item.category === 'platform') {
      const updated = await api.jobs.cancel(item.id)
      get().upsertPlatformJob(updated)
      return
    }
    if (item.category === 'decision') {
      const updated = await api.harness.cancelDecisionJob(item.id)
      get().upsertDecisionJob(updated)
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
