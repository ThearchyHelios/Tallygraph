import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { ArrowRight, Filter, Search } from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type { MonitoringIncident, SemanticMetricSummary } from '../../api/monitoring'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { MonitoringLayout } from './MonitoringLayout'
import { IncidentStateBadge, resolutionLabels, SeverityBadge, TrustBadge } from './MonitoringCharts'

export function MonitoringIncidentsPage() {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const watchId = params.get('watch_id')
  const [watchName, setWatchName] = useState('')
  const [items, setItems] = useState<MonitoringIncident[]>([])
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState(false)
  const [metrics, setMetrics] = useState<SemanticMetricSummary[]>([])
  const [cursor, setCursor] = useState<string | null>(null)
  const current = useRef(0)

  // Filters
  const [stateFilter, setStateFilter] = useState('needs_followup')
  const [sevFilter, setSevFilter] = useState('')
  const [resFilter, setResFilter] = useState('')
  const [recFilter, setRecFilter] = useState<'' | 'true' | 'false'>('')
  const [metricFilter, setMetricFilter] = useState('')
  const [scopeQuery, setScopeQuery] = useState('')

  useEffect(() => {
    let active = true
    monitoringApi.listEnabledMetrics()
      .then(res => { if (active) setMetrics(res.items) })
      .catch(e => { if (active) toast.error(e) })
    return () => { active = false }
  }, [])

  useEffect(() => {
    setWatchName('')
    if (!watchId) return
    let active = true
    monitoringApi.getWatch(watchId)
      .then(watch => { if (active) setWatchName(watch.name) })
      .catch(() => { if (active) setWatchName('监控已不可用或无权查看') })
    return () => { active = false }
  }, [watchId])

  const load = useCallback(async (next?: string) => {
    const request = ++current.current
    setLoading(true)
    setFailed(false)
    if (!next) {
      setItems([])
      setCursor(null)
    }
    try {
      if (watchId !== null && !watchId.trim()) {
        setFailed(true)
        return
      }
      const res = await monitoringApi.listIncidents({
        watch_id: watchId ?? undefined,
        state: stateFilter || undefined,
        severity: sevFilter || undefined,
        resolution_state: resFilter || undefined,
        metric_recovered: recFilter === '' ? undefined : recFilter === 'true',
        metric_key: metricFilter.trim() || undefined,
        scope_query: scopeQuery.trim() || undefined,
        cursor: next,
        limit: 50,
      })
      if (current.current !== request) return
      setItems(prev => next ? Array.from(new Map([...prev, ...res.items].map(i => [i.id, i])).values()) : res.items)
      setCursor(res.next_cursor)
    } catch (e) {
      if (current.current !== request) return
      if (!next) setFailed(true)
      toast.error(e)
    } finally {
      if (current.current === request) setLoading(false)
    }
  }, [watchId, stateFilter, sevFilter, resFilter, recFilter, metricFilter, scopeQuery])

  useEffect(() => {
    void load()
    return () => { ++current.current }
  }, [load])

  return (
    <MonitoringLayout
      title={stateFilter === 'needs_followup' ? '待处理' : '异常记录'}
      subtitle="待处理包括仍在持续的异常，以及指标已恢复但原因还需复核的事件。选择全部事件可查历史。"
      hasDemoData={items.some((i) => (i.watch_name ?? '').startsWith('[合成演示]'))}
      onRefresh={() => void load()}
    >
      <div className="flex flex-col gap-4">
        {/* Filter Bar */}
        <section className="rounded-xl border bg-panel p-3.5">
          {watchId !== null && (
            <div className="mb-3 flex flex-wrap items-center gap-3 border-b pb-3 text-xs">
              <span>仅查看一条监控　<b>{watchName || (watchId ? '正在核对…' : '链接不完整')}</b></span>
              <Link className="text-accent hover:underline" to="/monitoring/incidents">查看全部监控</Link>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-2.5 text-xs">
            <span className="inline-flex items-center gap-1 text-2xs font-medium text-dim">
              <Filter size={12} />
              筛选
            </span>
            <div className="relative flex-1 min-w-44 max-w-64">
              <Search size={13} className="pointer-events-none absolute left-2.5 top-2 text-faint" />
              <input
                className="field h-7 pl-8 text-xs"
                value={scopeQuery}
                onChange={(e) => setScopeQuery(e.target.value)}
                placeholder="搜索业务对象或异常标题…"
              />
            </div>
            <select
              className="field h-7 w-40 text-xs"
              aria-label="按指标筛选"
              value={metricFilter}
              onChange={(e) => setMetricFilter(e.target.value)}
            >
              <option value="">全部指标</option>
              {metrics.map(m => (
                <option key={m.key} value={m.key}>{[m.name, m.unit, m.description].filter(Boolean).join(' · ')}</option>
              ))}
            </select>
            <select
              className="field h-7 w-28 text-xs"
              aria-label="严重度"
              value={sevFilter}
              onChange={(e) => setSevFilter(e.target.value)}
            >
              <option value="">全部严重度</option>
              <option value="critical">严重</option>
              <option value="high">高</option>
              <option value="warning">中</option>
              <option value="info">低</option>
            </select>
            <select
              className="field h-7 w-32 text-xs"
              aria-label="事件状态"
              value={stateFilter}
              onChange={(e) => setStateFilter(e.target.value)}
            >
              <option value="needs_followup">待处理</option>
              <option value="">全部事件</option>
              <option value="detected">首次发现</option>
              <option value="ongoing">持续异常</option>
              <option value="escalated">异常加剧</option>
              <option value="pending_review">等待复核</option>
              <option value="confirmed">已确认</option>
              <option value="rejected">已驳回</option>
              <option value="recovered">指标已恢复</option>
              <option value="retracted">数据更正已撤销</option>
              <option value="reopened">已重开</option>
              <option value="closed">已关闭</option>
            </select>
            <select
              className="field h-7 w-28 text-xs"
              aria-label="复核状态"
              value={resFilter}
              onChange={(e) => setResFilter(e.target.value)}
            >
              <option value="">全部复核状态</option>
              {Object.entries(resolutionLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <select
              className="field h-7 w-28 text-xs"
              aria-label="是否恢复"
              value={recFilter}
              onChange={(e) => setRecFilter(e.target.value as '' | 'true' | 'false')}
            >
              <option value="">是否恢复</option>
              <option value="false">尚未恢复</option>
              <option value="true">指标已恢复</option>
            </select>
          </div>
        </section>

        {/* Aggregated Incident Table */}
        <section className="overflow-hidden rounded-xl border bg-panel">
          {failed ? (
            <div role="alert" className="p-8 text-center text-xs">
              暂时无法核对异常记录。
              <button type="button" className="btn btn-sm" onClick={() => void load()}>重试</button>
            </div>
          ) : loading && !items.length ? (
            <div className="flex h-48 items-center justify-center gap-2 text-xs text-dim">
              <Spinner size={14} />
              加载异常事件…
            </div>
          ) : items.length === 0 ? (
            <div className="p-10 text-center text-xs text-dim">
              当前筛选条件下没有匹配的异常事件。
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-xs tnum">
                <thead>
                  <tr className="border-b bg-elev/50 text-2xs text-faint">
                    <th className="px-3 py-2.5 font-medium">异常事件 / 范围</th>
                    <th className="px-2.5 py-2.5 font-medium whitespace-nowrap">当前 / 基准</th>
                    <th className="px-2.5 py-2.5 font-medium whitespace-nowrap">峰值偏离</th>
                    <th className="px-2.5 py-2.5 font-medium whitespace-nowrap">持续窗口</th>
                    <th className="px-2.5 py-2.5 font-medium">主要影响</th>
                    <th className="px-2.5 py-2.5 font-medium whitespace-nowrap">可信度</th>
                    <th className="px-2.5 py-2.5 font-medium whitespace-nowrap">状态 / 复核</th>
                    <th className="px-3 py-2.5 text-right font-medium whitespace-nowrap">操作</th>
                  </tr>
                </thead>
                <tbody className="divide-y">
                  {items.map((inc) => {
                    const fc = inc.summary_fact_card || {}
                    const label = metrics.find(m => m.key === inc.metric_key)?.name || inc.watch_name || '历史监控'
                    return (
                      <tr key={inc.id} className="hover:bg-hover/40">
                        <td className="max-w-[260px] px-3 py-3">
                          <div className="flex items-center gap-1.5">
                            <SeverityBadge severity={inc.severity} />
                            <Link
                              to={`/monitoring/incidents/${inc.id}`}
                              className="truncate font-semibold text-fg hover:text-accent"
                              title={inc.summary_title}
                            >
                              {inc.summary_title}
                            </Link>
                          </div>
                          <div className="mt-0.5 truncate text-2xs text-dim" title={`${label} · ${inc.scope_label}`}>
                            {label} · {inc.scope_label}
                            {inc.last_seen_at && <span className="ml-1.5 text-faint">{formatDateTime(inc.last_seen_at)}</span>}
                          </div>
                        </td>
                        <td className="px-2.5 py-3 whitespace-nowrap">
                          <div className="font-medium text-fg">
                            {inc.latest_metric_value != null
                              ? `${inc.latest_metric_value.toFixed(2)}${inc.unit ?? ''}`
                              : '—'}
                          </div>
                          <div className="text-2xs text-faint">
                            基准 {inc.latest_expected_value != null ? `${inc.latest_expected_value.toFixed(2)}${inc.unit ?? ''}` : '—'}
                          </div>
                        </td>
                        <td className="px-2.5 py-3 whitespace-nowrap font-semibold text-[var(--err)]">
                          {inc.peak_delta != null ? `${inc.peak_delta > 0 ? '+' : ''}${inc.peak_delta.toFixed(2)}` : '—'}
                        </td>
                        <td className="px-2.5 py-3 whitespace-nowrap text-2xs">
                          <div className="text-fg">{inc.first_period} ~ {inc.latest_period}</div>
                          <div className="text-faint">连续 {inc.consecutive_periods} 期 · {inc.occurrence_count} 次</div>
                        </td>
                        <td className="max-w-[165px] px-2.5 py-3 text-2xs text-dim">
                          <div className="truncate text-fg" title={String(fc.top_contributor || '待诊断')}>{String(fc.top_contributor || '待诊断')}</div>
                          <div className="truncate text-faint" title={String(fc.concentrated_object || '')}>{String(fc.concentrated_object || '')}</div>
                        </td>
                        <td className="px-2.5 py-3 whitespace-nowrap">
                          <TrustBadge level={inc.trust_level} compact />
                        </td>
                        <td className="px-2.5 py-3 whitespace-nowrap">
                          <div className="flex flex-col items-start gap-1">
                            <IncidentStateBadge state={inc.state} />
                            <span className="text-[11px] text-faint">
                              {resolutionLabels[inc.resolution_state] ?? '待核实'}
                              {inc.metric_recovered ? ' · 已恢复' : ''}
                            </span>
                          </div>
                        </td>
                        <td className="px-3 py-3 text-right whitespace-nowrap">
                          <button
                            type="button"
                            className="btn btn-xs"
                            onClick={() => navigate(`/monitoring/incidents/${inc.id}`)}
                          >
                            详情
                            <ArrowRight size={12} />
                          </button>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
              {cursor && (
                <div className="border-t p-3 text-center">
                  <button type="button" className="btn btn-sm" disabled={loading} onClick={() => void load(cursor)}>
                    {loading ? '加载中…' : '查看更多事件'}
                  </button>
                </div>
              )}
            </div>
          )}
        </section>
      </div>
    </MonitoringLayout>
  )
}
