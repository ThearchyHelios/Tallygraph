import {useEffect, useState} from 'react'
import {ApiError, type RequestOptions} from '../../api/http'
import {monitoringApi, type MonitoringWatch} from '../../api/monitoring'
import {Spinner} from '../../components/ui'

// Each section belongs to a specific detail response. Refreshing even the same watch
// invalidates the previous sections. Cancelling releases browser connections on switch.
type Read<T> = (id: string, options: RequestOptions) => Promise<T>
type Result<T> = {watch: MonitoringWatch; attempt: number; data?: T; failed?: boolean; unavailable?: boolean}

function useSection<T>(watch: MonitoringWatch | null, read: Read<T>) {
  const [result, setResult] = useState<Result<T>>()
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (!watch) return
    const controller = new AbortController()
    const {signal} = controller
    void read(watch.id, {signal, timeoutMs: 20000}).then(data => {
      if (!signal.aborted) setResult({watch, attempt, data})
    }).catch(error => {
      if (signal.aborted) return
      // The health endpoint can translate calculation errors to watch_not_found.
      // Keep the authorized task visible unless access was explicitly revoked.
      const unavailable = error instanceof ApiError && error.code === 'watch_forbidden'
      setResult({watch, attempt, failed: true, unavailable})
    })
    return () => controller.abort()
  }, [watch, attempt, read])
  const current = result?.watch === watch && result?.attempt === attempt ? result : undefined
  return {
    data: current?.data, loading: !!watch && !current, failed: !!current?.failed,
    unavailable: !!current?.unavailable, retry: () => setAttempt(n => n + 1),
  }
}

function rowsFor<T extends {watch_id: string}>(id: string, rows: T[]) {
  if (!Array.isArray(rows) || rows.some(row => row?.watch_id !== id)) throw new Error('记录与所选监控不一致')
  return rows
}

const readVersions = async (id: string, options: RequestOptions) =>
  rowsFor(id, (await monitoringApi.listWatchVersions(id, options)).items)
const readObservations = async (id: string, options: RequestOptions) =>
  rowsFor(id, (await monitoringApi.listWatchObservations(id, {limit: 40}, options)).items)
async function readHealth(id: string, options: RequestOptions) {
  const health = await monitoringApi.getWatchHealth(id, options)
  if (health.watch_id !== id || !health.by_gate_status || !health.by_trust_level ||
      (health.schedule_coverage && !Array.isArray(health.schedule_coverage.items))) {
    throw new Error('监控健康状态不完整')
  }
  return health
}
const readPeriod = (id: string, options: RequestOptions) =>
  monitoringApi.getWatchContext(id, undefined, options)

export function useWatchSections(watch: MonitoringWatch | null) {
  const versions = useSection(watch, readVersions)
  const observations = useSection(watch, readObservations)
  const health = useSection(watch, readHealth)
  // Only the manual check input uses the suggested period. Opening a draft should
  // never require reading the metric's source.
  const period = useSection(watch?.latest_version && watch.state !== 'archived' ? watch : null, readPeriod)
  const unavailable = [versions, observations, health, period].some(section => section.unavailable)
  return {versions, observations, health, period, unavailable}
}

export function WatchSectionStatus({title, section}: {
  title: string
  section: {loading: boolean; failed: boolean; retry: () => void}
}) {
  if (section.loading) return <div role="status" className="flex items-center gap-2 p-3 text-xs text-dim">
    <Spinner size={14}/>正在加载{title}…
  </div>
  if (!section.failed) return null
  return <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg border p-3 text-xs">
    暂时无法加载{title}。
    <button className="btn btn-xs" type="button" onClick={section.retry}>重试加载{title}</button>
  </div>
}
