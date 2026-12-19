import { useEffect, useRef } from 'react'
import { api } from '../api/client'
import { followPlatformJob, type PlatformJob } from '../api/jobs'
import { useBackgroundTasks } from '../store/backgroundTasks'

/**
 * 挂载时按 dedupeKey（或 kind）查找服务端仍在执行的后台作业并重新接管进度流；
 * 组件卸载时仅 abort 前端订阅（detach），绝不取消服务端后台执行。
 */
export function useAttachPlatformJob<T = Record<string, unknown>>(opts: {
  enabled?: boolean
  dedupeKey?: string | null
  kind?: string
  onAttach?: (job: PlatformJob) => void
  onUpdate?: (job: PlatformJob) => void
  onSucceeded?: (result: T, job: PlatformJob) => void
  onError?: (err: unknown, job: PlatformJob) => void
  onSettled?: () => void
  onDetach?: () => void
  onChecked?: (found: boolean) => void
}) {
  const { enabled = true, dedupeKey, kind } = opts
  const cbRef = useRef(opts)
  cbRef.current = opts

  useEffect(() => {
    if (!enabled || (!dedupeKey && !kind)) return
    const controller = new AbortController()
    let attached = false
    let settled = false
    void (async () => {
      try {
        const res = await api.jobs.list({
          activeOnly: true,
          ...(dedupeKey ? { dedupeKey } : {}),
          ...(kind ? { kind } : {}),
          limit: 5,
        })
        if (controller.signal.aborted) return
        const job = res.jobs?.[0]
        if (!job) {
          cbRef.current.onChecked?.(false)
          return
        }
        attached = true
        useBackgroundTasks.getState().upsertPlatformJob(job)
        cbRef.current.onAttach?.(job)
        cbRef.current.onChecked?.(true)
        try {
          const { job: finalJob, result } = await followPlatformJob<T>(job, {
            signal: controller.signal,
            onUpdate: (j) => {
              useBackgroundTasks.getState().upsertPlatformJob(j)
              cbRef.current.onUpdate?.(j)
            },
          })
          settled = true
          if (!controller.signal.aborted) {
            cbRef.current.onSucceeded?.(result, finalJob)
          }
        } catch (err) {
          settled = true
          if (!(err instanceof DOMException && err.name === 'AbortError') && !controller.signal.aborted) {
            cbRef.current.onError?.(err, job)
          }
        } finally {
          if (attached && !controller.signal.aborted) {
            cbRef.current.onSettled?.()
          }
        }
      } catch {
        if (!controller.signal.aborted) cbRef.current.onChecked?.(false)
      }
    })()
    return () => {
      controller.abort()
      if (attached && !settled) {
        cbRef.current.onDetach?.()
      }
    }
  }, [enabled, dedupeKey, kind])
}
