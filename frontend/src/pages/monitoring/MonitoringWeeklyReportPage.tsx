import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Check, Copy, Download, ExternalLink, FileText, ShieldAlert } from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type { WeeklyReport } from '../../api/monitoring'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { MonitoringLayout } from './MonitoringLayout'
import { GateBadge, IncidentStateBadge, SeverityBadge } from './MonitoringCharts'

// Page the same authorized snapshot used for the totals and the Markdown.
function ReportRows<T>({ label, rows, children }: {
  label: string
  rows: T[]
  children: (row: T, index: number) => ReactNode
}) {
  const [page, setPage] = useState(0)
  const size = 20
  const start = Math.min(page * size, Math.floor(Math.max(0, rows.length - 1) / size) * size)
  const end = Math.min(rows.length, start + size)
  return (
    <>
      <div className="flex flex-wrap items-center gap-2 text-xs text-dim">
        <span aria-live="polite">{label}共 {rows.length} 条{rows.length > size && ` · 显示 ${start + 1}–${end}`}</span>
        {rows.length > size && (
          <>
            <button type="button" className="btn btn-xs" aria-label={label + '上一页'}
              disabled={!start} onClick={() => setPage(start / size - 1)}>上一页</button>
            <button type="button" className="btn btn-xs" aria-label={label + '下一页'}
              disabled={end >= rows.length} onClick={() => setPage(start / size + 1)}>下一页</button>
          </>
        )}
      </div>
      {rows.slice(start, end).map((row, index) => children(row, start + index))}
    </>
  )
}

export function MonitoringWeeklyReportPage() {
  const [days, setDays] = useState(14)
  const [metricKey, setMetricKey] = useState('')
  const [report, setReport] = useState<WeeklyReport | null>(null)
  const [loading, setLoading] = useState(true)
  const [copied, setCopied] = useState(false)

  const sequence = useRef(0)
  const load = useCallback(async () => {
    const current = ++sequence.current
    setReport(null)
    setCopied(false)
    setLoading(true)
    try {
      const res = await monitoringApi.getWeeklyReport({
        days,
        metric_key: metricKey.trim() || undefined,
      })
      if (sequence.current === current) setReport(res)
    } catch (e) {
      if (sequence.current === current) toast.error(e)
    } finally {
      if (sequence.current === current) setLoading(false)
    }
  }, [days, metricKey])

  useEffect(() => {
    void load()
    const refresh = () => void load()
    window.addEventListener('focus', refresh)
    return () => {
      sequence.current++
      window.removeEventListener('focus', refresh)
    }
  }, [load])

  const handleCopyMd = async () => {
    if (!report) return
    try {
      await navigator.clipboard.writeText(report.markdown)
      setCopied(true)
      toast.ok('已复制周报 Markdown 内容')
      setTimeout(() => setCopied(false), 1800)
    } catch {
      toast.error('复制失败，请使用下载按钮导出')
    }
  }

  const handleDownloadMd = async () => {
    try {
      const md = await monitoringApi.downloadWeeklyMarkdown({
        days,
        metric_key: metricKey.trim() || undefined,
      })
      const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `agentlab-weekly-report-${report?.period_from ?? 'latest'}.md`
      a.click()
      URL.revokeObjectURL(url)
      toast.ok('已导出经营分析周报 Markdown 文件')
    } catch (e) {
      toast.error(e)
    }
  }

  return (
    <MonitoringLayout
      title="智能监控 · 经营分析周报"
      subtitle={
        report
          ? `统计窗口 ${report.period_from} ~ ${report.period_to} · 基于真实监控历史自动汇总，每条异常均可直达原始归因证据`
          : '基于真实监控历史生成周期性经营分析报告'
      }
      onRefresh={() => void load()}
      actions={
        <div className="flex items-center gap-2">
          <button type="button" className="btn btn-sm" disabled={!report} onClick={() => void handleCopyMd()}>
            {copied ? <Check size={13} className="text-[var(--ok)]" /> : <Copy size={13} />}
            {copied ? '已复制' : '复制 Markdown'}
          </button>
          <button type="button" className="btn btn-sm btn-primary" disabled={!report} onClick={() => void handleDownloadMd()}>
            <Download size={13} />
            导出 Markdown
          </button>
        </div>
      }
    >
      <div className="flex flex-col gap-5">
        {/* Controls */}
        <section className="flex flex-wrap items-center gap-3 rounded-xl border bg-panel p-3.5 text-xs">
          <label className="text-2xs text-dim">报告周期：</label>
          {[7, 14, 30].map((d) => (
            <button
              key={d}
              type="button"
              onClick={() => setDays(d)}
              className={
                days === d
                  ? 'rounded-md bg-accent px-2.5 py-1 text-2xs font-medium text-white'
                  : 'rounded-md border bg-elev px-2.5 py-1 text-2xs text-dim hover:text-fg'
              }
            >
              近 {d} 期
            </button>
          ))}
          <input
            className="field ml-2 h-7 w-44 mono text-xs"
            value={metricKey}
            onChange={(e) => setMetricKey(e.target.value)}
            placeholder="按指标 key 筛选（可选）"
          />
          {report && (
            <span className="ml-auto text-2xs text-faint">生成于 {formatDateTime(report.generated_at)}</span>
          )}
          <p className="w-full text-2xs text-dim">
            持续监控按最近 {days} 个统计期汇总，单次检查按近 {days} 天的封存时间列出。待闭环事项包含前期遗留。
          </p>
        </section>

        {loading && !report ? (
          <div className="flex h-60 items-center justify-center gap-2 text-sm text-dim">
            <Spinner />
            正在汇总监控历史生成经营分析周报…
          </div>
        ) : report ? (
          <div className="flex flex-col gap-5">
            {/* 1. Overall Changes Table */}
            <section className="rounded-xl border bg-panel p-5">
              <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold text-fg">
                <FileText size={15} className="text-accent" />
                1. 本周期整体指标变化
              </h2>
              {report.overall_changes.length === 0 ? (
                <p className="text-xs text-dim">本周期暂无指标观察数据。</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-left text-xs tnum">
                    <thead>
                      <tr className="border-b text-2xs text-faint">
                        <th className="py-2 pr-3 font-medium">监控任务</th>
                        <th className="py-2 pr-3 font-medium">最新期</th>
                        <th className="py-2 pr-3 font-medium">最新值</th>
                        <th className="py-2 pr-3 font-medium">对比基准</th>
                        <th className="py-2 pr-3 font-medium">周期均值</th>
                        <th className="py-2 pr-3 font-medium">异常触发</th>
                        <th className="py-2 font-medium">质量阻断</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y">
                      {report.overall_changes.map((r, i) => (
                        <tr key={i}>
                          <td className="py-2.5 pr-3 font-medium text-fg">
                            {String(r.watch_name)} · {String(r.scope_label)}
                            <span className="ml-1.5 mono text-2xs text-faint">{String(r.metric_key)}</span>
                          </td>
                          <td className="py-2.5 pr-3 mono">{String(r.latest_period)}</td>
                          <td className="py-2.5 pr-3 font-semibold">
                            {r.latest_value != null ? `${String(r.latest_value)}${String(r.unit ?? '')}` : '缺失'}
                          </td>
                          <td className="py-2.5 pr-3 text-dim">
                            {r.latest_expected != null ? `${String(r.latest_expected)}${String(r.unit ?? '')}` : '—'}
                          </td>
                          <td className="py-2.5 pr-3 text-dim">
                            {r.period_avg != null ? `${String(r.period_avg)}${String(r.unit ?? '')}` : '—'}
                          </td>
                          <td className="py-2.5 pr-3 text-[var(--err)] font-medium">{String(r.breach_count)}</td>
                          <td className="py-2.5 text-[var(--warn)]">{String(r.quality_blocked_count)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            {/* 2. Core Anomalies with Deep Links to Evidence */}
            <section className="rounded-xl border bg-panel p-5">
              <h2 className="mb-3 text-sm font-semibold text-fg">
                2. 核心异常与主要影响因素（点击直达原始归因与证据）
              </h2>
              {report.core_anomalies.length === 0 ? (
                <p className="text-xs text-dim">本周期未发生触发异常事件。</p>
              ) : (
                <div className="space-y-2.5">
                  <ReportRows label="本周期异常事件" rows={report.core_anomalies}>{(a) => (
                    <div
                      key={String(a.incident_id)}
                      className="flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-elev/40 px-4 py-3 text-xs"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <SeverityBadge severity={String(a.severity)} />
                          <IncidentStateBadge state={String(a.state)} />
                          <span className="font-semibold text-fg">{String(a.summary_title)}</span>
                          <span className="mono text-2xs text-faint">
                            {String(a.first_period)} ~ {String(a.latest_period)}
                          </span>
                        </div>
                        <div className="mt-1 text-2xs text-dim">
                          峰值偏离 <b className="text-[var(--err)] tnum">{String(a.peak_delta ?? '—')}</b> ·
                          最大贡献 <b className="text-fg">{String(a.top_contributor)}</b> ·
                          集中对象 <b className="text-fg">{String(a.concentrated_object)}</b>
                        </div>
                        {Array.isArray(a.event_clues_summary) && (a.event_clues_summary as string[]).length > 0 && (
                          <div className="mt-1 text-[11px] text-dim">
                            关联线索（非因果）：{(a.event_clues_summary as string[]).join('；')}
                          </div>
                        )}
                        {a.incident_timing && (
                          <div className="mt-1 text-xs text-dim">
                            首次越线 {a.incident_timing.onset_period ?? '待核实'} · 触发期 {a.incident_timing.trigger_period}
                            {a.incident_timing.limitation && <p>{a.incident_timing.limitation}</p>}
                          </div>
                        )}
                        {Number(a.unverifiable_event_count ?? 0) > 0 && (
                          <div className="mt-1 text-[11px] text-[var(--warn)]">
                            事件归属无法核实（已按安全边界停止跨上级事件关联）
                          </div>
                        )}
                      </div>
                      <Link
                        to={String(a.link)}
                        className="btn btn-xs shrink-0"
                      >
                        查看归因与证据
                        <ExternalLink size={12} />
                      </Link>
                    </div>
                  )}</ReportRows>
                </div>
              )}
            </section>

            {/* 2.5 Standalone Check & Attribution Runs */}
            {(report.standalone_checks?.length ?? 0) > 0 && (
              <section className="rounded-xl border bg-panel p-5">
                <h2 className="mb-3 text-sm font-semibold text-fg">
                  单次检查与归因单汇总
                </h2>
                <div className="space-y-2.5">
                  <ReportRows label="单次检查" rows={report.standalone_checks!}>{(sc) => (
                    <div
                      key={sc.run_id}
                      className="flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-elev/40 px-4 py-3 text-xs"
                    >
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-semibold text-fg">
                            {sc.metric_name} · {sc.scope_label}
                          </span>
                          <span className="mono text-2xs text-faint">
                            {sc.base_period} → {sc.target_period}
                          </span>
                          <span className="rounded border bg-panel px-1.5 py-0.5 mono text-[10px] text-dim">
                            {sc.trust_level}
                          </span>
                          {sc.observation_only && (
                            <span
                              className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                              style={{
                                background: 'color-mix(in srgb, var(--warn) 14%, transparent)',
                                color: 'var(--warn)',
                              }}
                            >
                              观测级分析边界
                            </span>
                          )}
                        </div>
                        <div className="text-2xs text-dim tnum">
                          主值{' '}
                          <b className="text-fg">
                            {sc.base_value != null ? sc.base_value.toFixed(2) : '—'}{sc.unit} →{' '}
                            {sc.target_value != null ? sc.target_value.toFixed(2) : '—'}{sc.unit}
                          </b>
                          {sc.delta != null && (
                            <>
                              {' · '}变化{' '}
                              <b className={sc.delta < 0 ? 'text-[var(--err)]' : 'text-[var(--ok)]'}>
                                {sc.delta > 0 ? '+' : ''}{sc.delta.toFixed(2)}
                                {sc.unit === '%' ? ' 个百分点' : sc.unit ? ` ${sc.unit}` : ''}
                              </b>
                            </>
                          )}
                          {' · '}最大贡献 <b className="text-fg">{sc.top_contributor}</b>
                          {' · '}Run <span className="mono">{sc.run_id.slice(0, 10)}</span>
                        </div>
                        {sc.event_clues_summary.length > 0 && (
                          <div className="text-[11px] text-dim">
                            关联线索（非因果）：{sc.event_clues_summary.join('；')}
                          </div>
                        )}
                      </div>
                      <Link to={sc.link} className="btn btn-xs shrink-0">
                        查看归因与证据
                        <ExternalLink size={12} />
                      </Link>
                    </div>
                  )}</ReportRows>
                </div>
              </section>
            )}

            {/* 3. Recurring, Recovered vs Unresolved & Data Quality */}
            <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
              <section className="rounded-xl border bg-panel p-5 space-y-3">
                <h2 className="text-sm font-semibold text-fg">3. 反复发生、已恢复与尚未解决事项</h2>
                <div className="grid grid-cols-3 gap-2.5 text-center text-xs tnum">
                  <div className="rounded-lg border bg-elev/40 p-3">
                    <div className="text-2xs text-dim">反复发生项</div>
                    <div className="mt-1 text-lg font-semibold text-[var(--warn)]">{report.recurring_issues.length}</div>
                  </div>
                  <div className="rounded-lg border bg-elev/40 p-3">
                    <div className="text-2xs text-dim">已恢复异常</div>
                    <div className="mt-1 text-lg font-semibold text-[var(--ok)]">{report.recovered_incidents.length}</div>
                  </div>
                  <div className="rounded-lg border bg-elev/40 p-3">
                    <div className="text-2xs text-dim">待闭环 / 未复核</div>
                    <div className="mt-1 text-lg font-semibold text-[var(--err)]">{report.unresolved_items.length}</div>
                  </div>
                </div>
                <p className="mt-2 text-xs text-dim">
                  待闭环事项中，{report.summary_counts.open_incident_count} 条仍在跟踪，{report.summary_counts.pending_review_count} 条待复核。同一事件可同时符合两项。
                </p>
                {report.recurring_issues.length > 0 && (
                  <div className="space-y-1 border-t pt-3 text-xs">
                    <ReportRows label="恢复后再次触发" rows={report.recurring_issues}>{(row, index) => (
                      <div key={index}>{String(row.watch_name)} · {String(row.scope_label)} · 共 {String(row.incident_count)} 段</div>
                    )}</ReportRows>
                  </div>
                )}
                {report.unresolved_items.length > 0 && (
                  <div className="space-y-2 border-t pt-3 text-xs">
                    <ReportRows label="待闭环事项" rows={report.unresolved_items}>{item => (
                      <Link key={String(item.incident_id)} to={String(item.link)} className="block hover:text-accent">
                        {String(item.summary_title)} · {item.metric_recovered ? '已恢复，待复核' : '尚未恢复'}
                      </Link>
                    )}</ReportRows>
                  </div>
                )}
                {report.improvement_tracking.length > 0 && (
                  <div className="pt-2">
                    <h3 className="text-xs font-semibold text-fg">改善措施与人工复核跟踪</h3>
                    <div className="mt-2 space-y-1.5 text-2xs text-dim">
                      <ReportRows label="改善与复核" rows={report.improvement_tracking}>{(imp, idx) => (
                        <div key={idx} className="rounded border bg-elev/40 px-3 py-2">
                          <Link to={String(imp.link)} className="font-semibold text-fg hover:text-accent">
                            {String(imp.watch_name)}
                          </Link>
                          <span className="ml-2 text-faint">({String(imp.actor)} · {String(imp.action)})</span>
                          {Boolean(imp.root_cause_note) && <div className="mt-0.5 text-fg">原因：{String(imp.root_cause_note)}</div>}
                          {Boolean(imp.improvement_action) && <div className="mt-0.5 text-accent">措施：{String(imp.improvement_action)}</div>}
                        </div>
                      )}</ReportRows>
                    </div>
                  </div>
                )}
              </section>

              <section className="rounded-xl border bg-panel p-5 space-y-3">
                <h2 className="flex items-center gap-1.5 text-sm font-semibold text-fg">
                  <ShieldAlert size={15} className="text-[var(--warn)]" />
                  4. 数据质量问题与下一周期关注建议
                </h2>
                {report.data_quality_issues.length === 0 ? (
                  <p className="text-xs text-dim">{report.overall_changes.length ? '本周期有效观察中没有质量阻断记录。' : '本周期尚无有效观察。'}</p>
                ) : (
                  <div className="space-y-1.5 text-2xs">
                    <ReportRows label="数据质量问题" rows={report.data_quality_issues}>{(dq, idx) => (
                      <div key={idx} className="flex items-start justify-between gap-2 rounded border bg-elev/40 px-3 py-2">
                        <div>
                          <span className="mono font-medium text-fg">{String(dq.period)}</span> · {String(dq.watch_name)} · {String(dq.scope_label)}
                          <p className="mt-0.5 text-dim">{String(dq.reason)}</p>
                        </div>
                        <GateBadge status={String(dq.gate_status)} />
                      </div>
                    )}</ReportRows>
                  </div>
                )}

                <div className="border-t pt-3">
                  <h3 className="text-xs font-semibold text-fg">下一周期建议关注事项</h3>
                  <ul className="mt-1.5 space-y-1 text-xs text-fg">
                    {report.next_period_focus.map((f, i) => (
                      <li key={i}>• {f}</li>
                    ))}
                  </ul>
                </div>
              </section>
            </div>
          </div>
        ) : (
          <p role="alert" className="text-sm">无法获取当前周报，请刷新重试。</p>
        )}
      </div>
    </MonitoringLayout>
  )
}
