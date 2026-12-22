import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowRight, Filter, Search } from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type { MonitoringIncident } from '../../api/monitoring'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { MonitoringLayout } from './MonitoringLayout'
import { IncidentStateBadge, SeverityBadge, TrustBadge } from './MonitoringCharts'

export function MonitoringIncidentsPage() {
  const navigate = useNavigate()
  const [items, setItems] = useState<MonitoringIncident[]>([])
  const [loading, setLoading] = useState(true)

  // Filters
  const [stateFilter, setStateFilter] = useState('')
  const [sevFilter, setSevFilter] = useState('')
  const [resFilter, setResFilter] = useState('')
  const [recFilter, setRecFilter] = useState<'' | 'true' | 'false'>('')
  const [metricFilter, setMetricFilter] = useState('')
  const [scopeQuery, setScopeQuery] = useState('')

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await monitoringApi.listIncidents({
        state: stateFilter || undefined,
        severity: sevFilter || undefined,
        resolution_state: resFilter || undefined,
        metric_recovered: recFilter === '' ? undefined : recFilter === 'true',
        metric_key: metricFilter.trim() || undefined,
        scope_query: scopeQuery.trim() || undefined,
        limit: 100,
      })
      setItems(res.items)
    } catch (e) {
      toast.error(e)
    } finally {
      setLoading(false)
    }
  }, [stateFilter, sevFilter, resFilter, recFilter, metricFilter, scopeQuery])

  useEffect(() => {
    void load()
  }, [load])

  return (
    <MonitoringLayout
      title="智能监控 · 异常中心"
      subtitle="同一持续异常自动聚合为单一事件，完整追踪偏离、诊断、恢复与人工复核生命周期"
      hasDemoData={items.some((i) => (i.watch_name ?? '').startsWith('[合成演示]'))}
      onRefresh={() => void load()}
    >
      <div className="flex flex-col gap-4">
        {/* Filter Bar */}
        <section className="rounded-xl border bg-panel p-3.5">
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
                placeholder="搜索工厂、产线、仓库或标题…"
              />
            </div>
            <input
              className="field h-7 w-40 mono text-xs"
              value={metricFilter}
              onChange={(e) => setMetricFilter(e.target.value)}
              placeholder="指标 key 过滤"
            />
            <select
              className="field h-7 w-28 text-xs"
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
              value={stateFilter}
              onChange={(e) => setStateFilter(e.target.value)}
            >
              <option value="">全部生命周期</option>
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
              value={resFilter}
              onChange={(e) => setResFilter(e.target.value)}
            >
              <option value="">全部复核态</option>
              <option value="unverified">待现场确认</option>
              <option value="confirmed">已确认根因</option>
              <option value="rejected">已驳回</option>
            </select>
            <select
              className="field h-7 w-28 text-xs"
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
          {loading ? (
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
                          <div className="mt-0.5 truncate text-2xs text-dim" title={`${inc.metric_key} · ${inc.scope_label}`}>
                            <span className="mono">{inc.metric_key}</span> · {inc.scope_label}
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
                          <div className="mono text-fg">{inc.first_period.slice(5)} ~ {inc.latest_period.slice(5)}</div>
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
                              {inc.resolution_state === 'unverified' ? '待确认' : inc.resolution_state}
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
            </div>
          )}
        </section>
      </div>
    </MonitoringLayout>
  )
}
