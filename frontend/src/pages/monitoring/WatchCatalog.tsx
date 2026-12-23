import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { monitoringApi, type SemanticMetricSummary } from '../../api/monitoring'
import { canBrowseDefinitions } from '../../components/shellCommands'
import { useAuth } from '../../store/auth'

type Catalog = {
  status: 'loading' | 'failed' | 'ready'
  items: SemanticMetricSummary[]
}

// Fetch the catalog independently of the current watch page. A failed request is
// not evidence that the person has no available metrics.
export function useWatchCatalog() {
  const [catalog, setCatalog] = useState<Catalog>({status: 'loading', items: []})
  const pending = useRef<Promise<Catalog> | null>(null)
  const loadCatalog = useCallback(() => {
    if (pending.current) return pending.current
    setCatalog({status: 'loading', items: []})
    pending.current = monitoringApi.listEnabledMetrics()
      .then(({items}): Catalog => ({
        status: 'ready',
        items: items.filter(m => ['day', 'week', 'month'].includes(m.default_time_grain || 'day')),
      }))
      .catch((): Catalog => ({status: 'failed', items: []}))
      .then(result => {
        pending.current = null
        setCatalog(result)
        return result
      })
    return pending.current
  }, [])
  useEffect(() => { void loadCatalog() }, [loadCatalog])
  return {catalog, loadCatalog}
}

export function WatchCatalogNotice({status, retry}: {status: Catalog['status']; retry: () => void}) {
  const me = useAuth(s => s.me)
  if (status === 'loading') return <p role="status" className="p-4 text-xs text-dim">正在核对可用的监控指标…</p>
  const failed = status === 'failed'
  return <div className="space-y-3 rounded-lg border bg-panel p-4 text-xs">
    <h3 className="text-sm font-medium">{failed ? '暂时无法加载监控指标' : '暂无可用于监控的指标'}</h3>
    <p className="leading-relaxed text-dim">
      {failed ? '未能读取指标列表，请重试。现有监控不会因本次加载失败而改变。'
        : '监控需要已发布、有权使用且支持按日、周或月统计的指标。已有指标看不到时，请联系管理员核对数据权限。'}
    </p>
    <div className="flex flex-wrap gap-2">
      <button type="button" onClick={retry} className="btn btn-sm">重新加载指标</button>
      {!failed && me && <>
        {canBrowseDefinitions(me) && <Link to="/metrics" className="btn btn-sm">查看指标目录</Link>}
        <Link to="/modeling?create=1" className="btn btn-sm btn-primary">提出建模需求</Link>
      </>}
    </div>
  </div>
}
