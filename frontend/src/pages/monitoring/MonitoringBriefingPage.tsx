import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Clock,
  Plus,
  ShieldAlert,
  Sparkles,
} from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type { MonitoringBriefing } from '../../api/monitoring'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { MonitoringLayout } from './MonitoringLayout'
import {
  GateBadge,
  IncidentStateBadge,
  SeverityBadge,
  TrendComparisonChart,
  TrustBadge,
} from './MonitoringCharts'

export function MonitoringBriefingPage() {
  const navigate = useNavigate()
  const [data, setData] = useState<MonitoringBriefing | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [demoBusy, setDemoBusy] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await monitoringApi.getBriefing()
      setData(res)
    } catch (e) {
      setError(e instanceof Error ? e.message : '加载经营简报失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const handleInitDemo = async () => {
    setDemoBusy(true)
    try {
      await monitoringApi.initDemo()
      toast.ok('已初始化隔离的双行业合成演示环境（TEEP 60天 + 订单履约率 70天，静默观察模式）')
      await load()
    } catch (e) {
      toast.error(e)
    } finally {
      setDemoBusy(false)
    }
  }

  const handleResetDemo = async () => {
    setDemoBusy(true)
    try {
      await monitoringApi.resetDemo()
      toast.info('已安全清理隔离合成演示数据')
      await load()
    } catch (e) {
      toast.error(e)
    } finally {
      setDemoBusy(false)
    }
  }

  const counts = data?.summary_counts

  return (
    <MonitoringLayout
      title="智能监控 · 经营简报"
      subtitle={
        data?.data_updated_at
          ? `数据最新核验于 ${formatDateTime(data.data_updated_at)} · 优先展示影响最大的异常与待复核事项`
          : '持续追踪关键业务指标，异常自动下钻归因并等待人工复核'
      }
      hasDemoData={data?.has_demo_data}
      demoBusy={demoBusy}
      onInitDemo={() => void handleInitDemo()}
      onResetDemo={() => void handleResetDemo()}
      onRefresh={() => void load()}
      actions={
        <Link to="/monitoring/watches?create=1" className="btn btn-sm btn-primary">
          <Plus size={13} />
          新建指标跟踪
        </Link>
      }
    >
      {loading && !data ? (
        <div className="flex h-60 items-center justify-center gap-2 text-sm text-dim">
          <Spinner />
          正在加载经营简报…
        </div>
      ) : error ? (
        <div className="rounded-xl border bg-panel p-6 text-center">
          <p className="text-sm text-[var(--err)]">{error}</p>
          <button type="button" className="btn btn-sm mt-3" onClick={() => void load()}>
            重试
          </button>
        </div>
      ) : data && counts && counts.total_watches === 0 ? (
        <div className="mx-auto max-w-2xl rounded-xl border bg-panel p-8 text-center">
          <div
            className="mx-auto mb-3 flex h-11 w-11 items-center justify-center rounded-xl"
            style={{ background: 'color-mix(in srgb, var(--accent) 14%, transparent)', color: 'var(--accent)' }}
          >
            <Sparkles size={20} />
          </div>
          <h2 className="text-base font-semibold text-fg">尚未配置指标持续追踪任务</h2>
          <p className="mt-2 text-xs leading-relaxed text-dim">
            您可以用自然语言描述监控需求（例如「每天早上八点检查所有发泡线的 TEEP，连续两天低于上周同日 3 个百分点自动分析原因」），
            或一键加载隔离的双行业合成演示环境（制造业 TEEP 60 天 + 物流订单履约率 70 天），完整体验回放、异常检测、自主归因与周报闭环。
          </p>
          <div className="mt-5 flex flex-wrap justify-center gap-2.5">
            <button
              type="button"
              className="btn btn-primary"
              disabled={demoBusy}
              onClick={() => void handleInitDemo()}
            >
              <Sparkles size={14} />
              {demoBusy ? '正在初始化合成演示…' : '一键加载双行业合成演示'}
            </button>
            <Link to="/monitoring/watches?create=1" className="btn">
              <Plus size={14} />
              自定义创建监控任务
            </Link>
          </div>
          <p className="mt-3 text-2xs text-faint">
            隔离演示数据均带有 [合成演示] 标识并默认静默观察，不会修改现有业务指标或发送任何外部通知。
          </p>
        </div>
      ) : data && counts ? (
        <div className="flex flex-col gap-5">
          {/* Compact Operational Status Strip */}
          <section className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
            {[
              { label: '已检查指标', val: counts.checked_metrics, sub: `共 ${counts.total_watches} 项追踪`, color: 'var(--text)' },
              { label: '运行正常', val: counts.normal_count, sub: '符合基准带', color: 'var(--ok)' },
              { label: '异常 / 预警', val: counts.anomaly_count, sub: '需重点关注', color: counts.anomaly_count > 0 ? 'var(--err)' : 'var(--text-dim)' },
              { label: '数据质量问题', val: counts.quality_issue_count, sub: '每个对象最近 30 期', color: counts.quality_issue_count > 0 ? 'var(--warn)' : 'var(--text-dim)' },
              { label: '待人工复核', val: counts.pending_review_count, sub: `待闭环共 ${counts.followup_count} 项`, color: counts.pending_review_count > 0 ? 'var(--warn)' : 'var(--ok)' },
              { label: '当前版本已恢复', val: counts.recovered_count, sub: '指标回到恢复带', color: 'var(--ok)' },
            ].map((item) => (
              <div key={item.label} className="rounded-xl border bg-panel px-4 py-3">
                <div className="text-2xs text-dim">{item.label}</div>
                <div className="mt-1 text-2xl font-semibold tracking-tight tnum" style={{ color: item.color }}>
                  {item.val}
                </div>
                <div className="mt-0.5 text-[11px] text-faint">{item.sub}</div>
              </div>
            ))}
          </section>

          {/* Grounded AI Executive Summary */}
          <section
            className="rounded-xl border px-4 py-3.5"
            style={{
              background: 'color-mix(in srgb, var(--accent) 6%, var(--bg-panel))',
              borderColor: 'color-mix(in srgb, var(--accent) 26%, var(--border))',
            }}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-accent">
                <Sparkles size={14} />
                今日 AI 经营简报摘要
              </div>
              <Link to="/monitoring/reports" className="text-2xs font-medium text-accent hover:underline">
                查看完整分析周报 →
              </Link>
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-fg">{data.ai_summary}</p>
          </section>

          {/* Main 2-Column Executive Grid: Priority Anomalies + Recovery / Quality */}
          <div className="grid grid-cols-1 gap-5 lg:grid-cols-[minmax(0,1.45fr)_minmax(0,1fr)]">
            {/* Priority Anomalies ranked by impact */}
            <section className="rounded-xl border bg-panel">
              <div className="flex items-center justify-between border-b px-4 py-3">
                <div className="flex items-center gap-2">
                  <AlertTriangle size={15} className="text-[var(--err)]" />
                  <h2 className="text-sm font-semibold text-fg">当前影响最大的异常事件</h2>
                  <span className="text-2xs text-faint">跟踪中 {counts.open_incident_count} 项 · 待闭环 {counts.followup_count} 项 · 展示前 {data.top_incidents.length} 项</span>
                </div>
                <Link to="/monitoring/incidents" className="text-xs text-accent hover:underline">
                  全部异常 →
                </Link>
              </div>
              <div className="divide-y">
                {data.top_incidents.length === 0 ? (
                  <div className="p-8 text-center text-xs text-dim">
                    当前没有待处理的异常事件。请结合最新读数与质量提示判断指标状态。
                  </div>
                ) : (
                  data.top_incidents.map((inc) => {
                    const fc = inc.summary_fact_card || {}
                    return (
                      <div
                        key={inc.id}
                        className="flex flex-col gap-2 px-4 py-3.5 transition-colors hover:bg-hover/50 sm:flex-row sm:items-center sm:justify-between"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <SeverityBadge severity={inc.severity} />
                            <IncidentStateBadge state={inc.state} />
                            {inc.needs_review && (
                              <span className="text-2xs text-dim">{inc.resolution_state === 'rejected' ? '解释已驳回，待复核' : '待复核'}</span>
                            )}
                            <TrustBadge level={inc.trust_level} compact />
                            <span className="text-2xs text-faint tnum">
                              {inc.first_period} ~ {inc.latest_period} · 持续 {inc.occurrence_count} 期
                            </span>
                          </div>
                          <Link
                            to={`/monitoring/incidents/${inc.id}`}
                            className="mt-1 block truncate text-sm font-semibold text-fg hover:text-accent"
                          >
                            {inc.summary_title}
                          </Link>
                          {inc.incident_timing && (
                            <div className="mt-1 text-xs leading-relaxed text-dim">
                              首次越线 {inc.incident_timing.onset_period ?? '待核实'} · 触发期 {inc.incident_timing.trigger_period}
                              {inc.incident_timing.limitation && <p className="text-fg">{inc.incident_timing.limitation}</p>}
                            </div>
                          )}
                          {inc.verified_claims?.length ? (
                            <div className="mt-2 space-y-1 text-xs text-dim">
                              {inc.verified_claims.slice(0, 3).map(c => <p key={c.claim_id}>{c.text}</p>)}
                              <p className="text-fg">下一步 · {inc.next_step || '打开详情核对证据及覆盖范围'}</p>
                            </div>
                          ) : (
                          <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-2xs text-dim">
                            <span>
                              偏离：<b className="text-[var(--err)] tnum">{String(fc.anomaly_magnitude || (inc.peak_delta != null ? `${inc.peak_delta}` : '—'))}</b>
                            </span>
                            <span>主要贡献：<b className="text-fg">{String(fc.top_contributor || '待下钻')}</b></span>
                            <span>集中对象：<b className="text-fg">{String(fc.concentrated_object || inc.scope_label)}</b></span>
                          </div>
                          )}
                        </div>
                        <button
                          type="button"
                          className="btn btn-sm shrink-0"
                          onClick={() => navigate(`/monitoring/incidents/${inc.id}`)}
                        >
                          归因详情
                          <ArrowRight size={13} />
                        </button>
                      </div>
                    )
                  })
                )}
              </div>
            </section>

            {/* Right Column: Recovery Progress + Data Quality Alerts */}
            <div className="flex flex-col gap-5">
              <section className="rounded-xl border bg-panel">
                <div className="flex items-center justify-between border-b px-4 py-3">
                  <div className="flex items-center gap-2">
                    <CheckCircle2 size={15} className="text-[var(--ok)]" />
                    <h2 className="text-sm font-semibold text-fg">恢复进展（展示 {data.recovery_progress.length} / {counts.recovered_count}）</h2>
                  </div>
                </div>
                <div className="divide-y">
                  {data.recovery_progress.length === 0 ? (
                    <div className="p-5 text-center text-xs text-faint">暂无近期已恢复的异常记录</div>
                  ) : (
                    data.recovery_progress.map((rec) => (
                      <Link
                        key={rec.incident_id}
                        to={`/monitoring/incidents/${rec.incident_id}`}
                        className="block px-4 py-3 transition-colors hover:bg-hover/50"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate text-xs font-semibold text-fg">{rec.summary_title}</span>
                          <span className="shrink-0 rounded px-1.5 py-0.5 text-2xs font-medium text-[var(--ok)]" style={{ background: 'color-mix(in srgb, var(--ok) 14%, transparent)' }}>
                            指标已恢复
                          </span>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-2xs text-dim">
                          <span>窗口：{rec.first_period} ~ {rec.latest_period}</span>
                          <span>
                            根因复核：
                            <b className={rec.resolution_state === 'unverified' ? 'text-[var(--warn)]' : 'text-fg'}>
                              {rec.resolution_state === 'unverified' ? '待现场确认' : rec.resolution_state}
                            </b>
                          </span>
                        </div>
                      </Link>
                    ))
                  )}
                </div>
              </section>

              <section className="rounded-xl border bg-panel">
                <div className="flex items-center justify-between border-b px-4 py-3">
                  <div className="flex items-center gap-2">
                    <ShieldAlert size={15} className="text-[var(--warn)]" />
                    <h2 className="text-sm font-semibold text-fg">数据质量阻断与缺口（展示 {Math.min(data.quality_alerts.length, 5)} / {counts.quality_issue_count}）</h2>
                  </div>
                </div>
                <div className="divide-y">
                  {data.quality_alerts.length === 0 ? (
                    <div className="p-5 text-center text-xs text-faint">当前统计范围内没有质量阻断记录</div>
                  ) : (
                    data.quality_alerts.slice(0, 5).map((qa) => (
                      <div key={qa.observation_id} className="px-4 py-3">
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate text-xs font-medium text-fg">{qa.watch_name}</span>
                          <div className="flex items-center gap-1.5">
                            <span className="mono text-2xs text-faint">{qa.period}</span>
                            <GateBadge status={qa.gate_status} />
                          </div>
                        </div>
                        <p className="mt-1 text-2xs leading-relaxed text-dim">{qa.scope_label} · {qa.reason}</p>
                      </div>
                    ))
                  )}
                </div>
              </section>
            </div>
          </div>

          {/* Key Metric Trends */}
          {data.key_trends.length > 0 && (
            <section>
              <div className="mb-3 flex items-center justify-between">
                <h2 className="text-sm font-semibold text-fg">关键指标趋势</h2>
                <Link to="/monitoring/watches" className="text-xs text-accent hover:underline">
                  管理全部跟踪任务 →
                </Link>
              </div>
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                {data.key_trends.map((tr) => (
                  <div key={tr.watch_id} className="rounded-xl border bg-panel p-4">
                    <div className="mb-2 flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <Link
                          to={`/monitoring/watches/${tr.watch_id}/replay`}
                          className="truncate text-sm font-semibold text-fg hover:text-accent"
                        >
                          {tr.watch_name}
                        </Link>
                        <div className="mt-0.5 flex flex-wrap items-center gap-2 text-2xs text-dim tnum">
                          <span className="mono">{tr.metric_key}</span>
                          <span className="inline-flex items-center gap-1">
                            <Clock size={11} />
                            最新 {tr.latest_period}
                          </span>
                          <GateBadge status={tr.latest_gate_status} />
                          <TrustBadge level={tr.latest_trust_level} compact />
                        </div>
                      </div>
                      <div className="shrink-0 text-right tnum">
                        <div className="text-xl font-semibold text-fg">
                          {tr.latest_value != null ? `${tr.latest_value.toFixed(2)}${tr.unit}` : '缺失'}
                        </div>
                        {tr.latest_delta != null && (
                          <div
                            className="text-2xs font-medium"
                            style={{ color: tr.latest_delta < 0 ? 'var(--err)' : 'var(--ok)' }}
                          >
                            {tr.latest_delta > 0 ? '+' : ''}
                            {tr.latest_delta.toFixed(2)} {tr.unit === '%' ? 'pp' : tr.unit}
                          </div>
                        )}
                      </div>
                    </div>
                    <TrendComparisonChart points={tr.points} unit={tr.unit} height={145} compact />
                  </div>
                ))}
              </div>
            </section>
          )}
        </div>
      ) : null}
    </MonitoringLayout>
  )
}
