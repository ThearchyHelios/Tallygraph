/**
 * 受管决策后台评估 Hook：直接复用主平台 `platform_jobs` + `useAttachPlatformJob`，零重复 SSE 代码。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../api/client'
import type { DecisionOutput } from '../api/decisions'
import { followPlatformJob, type PlatformJob } from '../api/jobs'
import { useAttachPlatformJob } from '../lib/useAttachPlatformJob'
import { useBackgroundTasks } from '../store/backgroundTasks'

export function useDecisionJob(opts: {
  onSucceeded?: (output: DecisionOutput, job: PlatformJob) => void
  onError?: (err: unknown) => void
} = {}) {
  const [activeJob, setActiveJob] = useState<PlatformJob | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  const cbRef = useRef(opts)
  cbRef.current = opts

  // 页面重新挂载时自动接管仍在执行的受管决策后台作业
  useAttachPlatformJob<DecisionOutput>({
    kind: 'decision_evaluate',
    onAttach: (job) => setActiveJob(job),
    onUpdate: (job) => setActiveJob(job),
    onSucceeded: (output, job) => {
      setActiveJob(null)
      cbRef.current.onSucceeded?.(output, job)
    },
    onError: (err) => {
      setActiveJob(null)
      cbRef.current.onError?.(err)
    },
  })

  useEffect(() => () => abortRef.current?.abort(), [])

  const submitEvaluation = useCallback(async (requestBody: Record<string, unknown>) => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    setSubmitting(true)
    try {
      const job = await api.decisions.evaluateBackground(requestBody)
      useBackgroundTasks.getState().upsertPlatformJob(job)
      setActiveJob(job)
      setSubmitting(false)
      const { job: finalJob, result } = await followPlatformJob<DecisionOutput>(job, {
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
      setSubmitting(false)
      setActiveJob(null)
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        cbRef.current.onError?.(err)
      }
      return null
    }
  }, [])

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
    submitEvaluation,
    cancelActiveJob,
  }
}
