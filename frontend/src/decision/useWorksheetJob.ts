/**
 * 假设推演工作表后台建模与重新建模 Hook：复用主平台 `platform_jobs` + `useAttachPlatformJob`，
 * 页面切换或刷新时自动续接进度，绝不因前端断连中断服务端建模。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../api/client'
import type { WorksheetPayload } from '../api/decisions'
import { followPlatformJob, type PlatformJob } from '../api/jobs'
import { useAttachPlatformJob } from '../lib/useAttachPlatformJob'
import { useBackgroundTasks } from '../store/backgroundTasks'

export function useWorksheetJob(opts: {
  dedupeKey?: string | null
  attachEnabled?: boolean
  onSucceeded?: (payload: WorksheetPayload, job: PlatformJob) => void
  onError?: (err: unknown) => void
} = {}) {
  const [activeJob, setActiveJob] = useState<PlatformJob | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  const cbRef = useRef(opts)
  cbRef.current = opts

  useAttachPlatformJob<WorksheetPayload>({
    enabled: opts.attachEnabled ?? true,
    kind: opts.dedupeKey ? undefined : 'decision_worksheet_build',
    dedupeKey: opts.dedupeKey ?? undefined,
    onAttach: (job) => setActiveJob(job),
    onUpdate: (job) => setActiveJob(job),
    onSucceeded: (payload, job) => {
      setActiveJob(null)
      cbRef.current.onSucceeded?.(payload, job)
    },
    onError: (err) => {
      setActiveJob(null)
      cbRef.current.onError?.(err)
    },
  })

  useEffect(() => () => abortRef.current?.abort(), [])

  const followSubmittedJob = useCallback(async (job: PlatformJob) => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    useBackgroundTasks.getState().upsertPlatformJob(job)
    setActiveJob(job)
    setSubmitting(false)
    try {
      const { job: finalJob, result } = await followPlatformJob<WorksheetPayload>(job, {
        signal: controller.signal,
        onUpdate: (j) => {
          useBackgroundTasks.getState().upsertPlatformJob(j)
          setActiveJob(j)
        },
      })
      setActiveJob(null)
      cbRef.current.onSucceeded?.(result, finalJob)
      return result
    } catch (err) {
      setActiveJob(null)
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        cbRef.current.onError?.(err)
      }
      return null
    }
  }, [])

  const submitCreate = useCallback(
    async (body: {
      problem?: string
      turn_id?: string | null
      use_llm?: boolean
      degraded_from_combinatorial?: boolean
    }) => {
      setSubmitting(true)
      try {
        const job = await api.decisions.createWorksheetBackground(body)
        return await followSubmittedJob(job)
      } catch (err) {
        setSubmitting(false)
        setActiveJob(null)
        cbRef.current.onError?.(err)
        return null
      }
    },
    [followSubmittedJob],
  )

  const submitRebuild = useCallback(
    async (worksheetId: string, body?: { use_llm?: boolean }) => {
      setSubmitting(true)
      try {
        const job = await api.decisions.rebuildWorksheetBackground(worksheetId, body)
        return await followSubmittedJob(job)
      } catch (err) {
        setSubmitting(false)
        setActiveJob(null)
        cbRef.current.onError?.(err)
        return null
      }
    },
    [followSubmittedJob],
  )

  const cancelActiveJob = useCallback(async () => {
    if (!activeJob) return
    try {
      const updated = await api.jobs.cancel(activeJob.job_id)
      useBackgroundTasks.getState().upsertPlatformJob(updated)
      setActiveJob(null)
    } catch {
      /* 忽略已结束任务取消竞态 */
    }
  }, [activeJob])

  return {
    activeJob,
    submitting,
    running: submitting || Boolean(activeJob && (activeJob.status === 'queued' || activeJob.status === 'running')),
    submitCreate,
    submitRebuild,
    cancelActiveJob,
  }
}
