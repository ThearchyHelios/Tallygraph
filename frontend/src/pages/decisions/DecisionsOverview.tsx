/**
 * 管理概览视图（/decisions/overview）。
 *
 * 按角色视角快速切换（管理概览 / 探索推演 / 我的待办），只做聚合展示与快捷跳转，不引入额外 RBAC 角色。
 */
import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  BarChart3,
  CheckCircle2,
  Compass,
  FlaskConical,
  Inbox,
  Layers,
  RefreshCw,
} from 'lucide-react'
import { api } from '../../api/client'
import type { DecisionSummaryReport } from '../../api/decisions'
import { EmptyState, PageHeader, Spinner, toast } from '../../components/ui'
import { CAUSAL_GRADE_LABEL } from '../../decision/components/format'
import { formatDateTime } from '../../lib/format'
import { useAtLeast } from '../../store/auth'

export function DecisionsOverview() {
  const isBuilder = useAtLeast('builder')
  const [summary, setSummary] = useState<DecisionSummaryReport | null>(null)
  const [loading, setLoading] = useState(true)

  const loadSummary = useCallback(async () => {
    setLoading(true)
    try {
      const data = await api.decisions.summary()
      setSummary(data)
    } catch (err) {
      toast.error(err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadSummary()
  }, [loadSummary])

  return (
    <div className="flex h-full flex-col" data-decisions-overview="">
      <PageHeader
        icon={<BarChart3 size={14} />}
        title="企业决策 · 管理概览"
        subtitle="汇总当前账号可见的待审批决策、本月执行量、事后偏差预警、高风险假设与各模型改选率"
        actions={
          <div className="flex items-center gap-2">
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              disabled={loading}
              onClick={() => void loadSummary()}
            >
              {loading ? <Spinner size={11} /> : <RefreshCw size={12} aria-hidden />} 刷新
            </button>
            {isBuilder && (
              <Link to="/decisions/models" className="btn btn-sm">
                <Layers size={12} aria-hidden /> 受管模型库
              </Link>
            )}
          </div>
        }
      />

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-5xl space-y-5 p-4">
          {/* 顶部三视角切换条 */}
          <nav
            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-panel px-3 py-2"
            aria-label="决策视角切换"
            data-decision-role-switcher=""
          >
            <div className="flex flex-wrap items-center gap-1.5">
              <Link to="/decisions/overview" className="btn btn-xs btn-primary" data-role-pill="overview">
                <BarChart3 size={12} aria-hidden /> 管理概览
              </Link>
              <Link to="/decisions" className="btn btn-xs btn-ghost" data-role-pill="explore">
                <Compass size={12} aria-hidden /> 探索推演
              </Link>
              <Link to="/apps?tab=inbox" className="btn btn-xs btn-ghost" data-role-pill="inbox">
                <Inbox size={12} aria-hidden /> 我的待办
              </Link>
            </div>
            {summary && (
              <span className="text-2xs text-faint">
                统计周期 {summary.month} · 共 {summary.total_decisions} 笔受管决策、{summary.total_worksheets} 份推演工作表
              </span>
            )}
          </nav>

          {loading && !summary ? (
            <div className="flex items-center justify-center gap-2 py-12 text-xs text-dim">
              <Spinner /> 正在聚合管理概览指标…
            </div>
          ) : !summary ? (
            <EmptyState
              icon={<BarChart3 size={20} />}
              title="暂时无法载入管理概览"
              body="请点击右上角刷新重试。"
            />
          ) : (
            <>
              {/* 顶部四项关键指标卡 */}
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4" data-overview-kpis="">
                <Link
                  to="/apps?tab=inbox"
                  className="rounded-lg border bg-panel p-3.5 transition-colors hover:border-[var(--accent)]"
                  data-kpi-card="pending"
                >
                  <div className="flex items-center justify-between text-2xs text-dim">
                    <span>待签批受管决策</span>
                    <Inbox size={13} style={{ color: 'var(--st-waiting)' }} aria-hidden />
                  </div>
                  <div className="tnum mt-1.5 text-2xl font-semibold text-fg">
                    {summary.pending_approvals_count}
                  </div>
                  <div className="mt-1 text-2xs text-faint">点击直达待办收件箱处理</div>
                </Link>

                <div className="rounded-lg border bg-panel p-3.5" data-kpi-card="executed">
                  <div className="flex items-center justify-between text-2xs text-dim">
                    <span>本月已签批 / 已执行</span>
                    <CheckCircle2 size={13} style={{ color: 'var(--st-done)' }} aria-hidden />
                  </div>
                  <div className="mt-1.5 flex items-baseline gap-3">
                    <div>
                      <span className="tnum text-2xl font-semibold text-fg" data-kpi-approved-month="">
                        {summary.approved_this_month_count}
                      </span>
                      <span className="ml-1 text-2xs text-dim">已签批</span>
                    </div>
                    <span className="text-faint">/</span>
                    <div>
                      <span className="tnum text-2xl font-semibold text-fg" data-kpi-executed-month="">
                        {summary.executed_this_month_count}
                      </span>
                      <span className="ml-1 text-2xs text-dim">已执行</span>
                    </div>
                  </div>
                  <div className="mt-1 text-2xs text-faint">统计月份 {summary.month}</div>
                </div>

                <div className="rounded-lg border bg-panel p-3.5" data-kpi-card="drifted">
                  <div className="flex items-center justify-between text-2xs text-dim">
                    <span>事后显著偏差预警</span>
                    <Activity
                      size={13}
                      style={{ color: summary.drifted_count > 0 ? 'var(--st-failed)' : 'var(--st-done)' }}
                      aria-hidden
                    />
                  </div>
                  <div
                    className="tnum mt-1.5 text-2xl font-semibold"
                    style={{ color: summary.drifted_count > 0 ? 'var(--st-failed)' : 'var(--text)' }}
                  >
                    {summary.drifted_count}
                  </div>
                  <div className="mt-1 text-2xs text-faint">Stage 7 偏差超阈值记录</div>
                </div>

                <div className="rounded-lg border bg-panel p-3.5" data-kpi-card="assumptions">
                  <div className="flex items-center justify-between text-2xs text-dim">
                    <span>高风险 / 未验证因果假设</span>
                    <AlertTriangle
                      size={13}
                      style={{ color: summary.high_risk_assumptions_count > 0 ? 'var(--st-waiting)' : 'var(--text-dim)' }}
                      aria-hidden
                    />
                  </div>
                  <div className="tnum mt-1.5 text-2xl font-semibold text-fg">
                    {summary.high_risk_assumptions_count}
                  </div>
                  <div className="mt-1 text-2xs text-faint">会翻转胜出或仅具相关性证据</div>
                </div>
              </div>

              {/* 2x2 可点击明细面板 */}
              <div className="grid gap-4 lg:grid-cols-2">
                {/* 1. 待审批清单 */}
                <section className="rounded-lg border bg-panel p-4 space-y-2.5" data-overview-pending-list="">
                  <div className="flex items-center justify-between">
                    <h2 className="text-xs font-semibold text-fg">待审批决策清单</h2>
                    <Link to="/apps?tab=inbox" className="text-2xs text-[var(--accent)] hover:underline">
                      打开待办收件箱
                    </Link>
                  </div>
                  {summary.pending_approvals.length === 0 ? (
                    <div className="rounded border bg-bg p-3 text-2xs text-faint">当前没有待签批的受管决策。</div>
                  ) : (
                    <div className="space-y-2">
                      {summary.pending_approvals.map((item) => (
                        <div
                          key={item.decision_id}
                          className="flex items-center justify-between gap-2 rounded-md border bg-bg px-3 py-2 text-xs"
                        >
                          <div className="min-w-0">
                            <Link
                              to={`/decisions/${encodeURIComponent(item.decision_id)}`}
                              className="block truncate font-medium text-fg hover:underline"
                            >
                              {item.trigger_event}
                            </Link>
                            <div className="text-2xs text-faint">
                              {item.model_title} · 拟选 {item.chosen_option_id || '—'} · {item.autonomy_level}
                            </div>
                          </div>
                          <Link
                            to={
                              item.approval_task_id
                                ? `/apps/inbox/${encodeURIComponent(item.approval_task_id)}`
                                : '/apps?tab=inbox'
                            }
                            className="btn btn-xs btn-primary shrink-0"
                          >
                            去签批 <ArrowRight size={11} aria-hidden />
                          </Link>
                        </div>
                      ))}
                    </div>
                  )}
                </section>

                {/* 2. 事后偏差预警 */}
                <section className="rounded-lg border bg-panel p-4 space-y-2.5" data-overview-drifted-list="">
                  <div className="flex items-center justify-between">
                    <h2 className="text-xs font-semibold text-fg">事后偏差显著预警</h2>
                    {isBuilder && (
                      <Link to="/decisions/models" className="text-2xs text-[var(--accent)] hover:underline">
                        前往模型校准
                      </Link>
                    )}
                  </div>
                  {summary.drifted_decisions.length === 0 ? (
                    <div className="rounded border bg-bg p-3 text-2xs text-faint">
                      暂未发现偏差超阈值的已回填决策。
                    </div>
                  ) : (
                    <div className="space-y-2">
                      {summary.drifted_decisions.map((item) => (
                        <Link
                          key={item.decision_id}
                          to={`/decisions/${encodeURIComponent(item.decision_id)}`}
                          className="flex items-center justify-between gap-2 rounded-md border bg-bg px-3 py-2 text-xs hover:border-[var(--accent)]"
                        >
                          <div className="min-w-0">
                            <div className="truncate font-medium text-fg">{item.trigger_event}</div>
                            <div className="text-2xs text-faint">
                              {item.model_title} · {formatDateTime(item.updated_at)}
                            </div>
                          </div>
                          <span
                            className="tnum shrink-0 rounded px-2 py-0.5 text-2xs font-semibold"
                            style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                          >
                            偏差 {(item.max_abs_relative_drift * 100).toFixed(1)}%
                          </span>
                        </Link>
                      ))}
                    </div>
                  )}
                </section>

                {/* 3. 高风险与未验证因果的关键假设 */}
                <section className="rounded-lg border bg-panel p-4 space-y-2.5" data-overview-assumptions-list="">
                  <div className="flex items-center justify-between">
                    <h2 className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                      <FlaskConical size={13} className="text-[var(--accent)]" aria-hidden />
                      高风险与未验证因果的关键假设
                    </h2>
                    <Link to="/decisions" className="text-2xs text-[var(--accent)] hover:underline">
                      新建探索推演
                    </Link>
                  </div>
                  {summary.high_risk_assumptions.length === 0 ? (
                    <div className="rounded border bg-bg p-3 text-2xs text-faint">
                      近期假设推演工作表中暂无触发胜出翻转或统计相关性警示的关键假设。
                    </div>
                  ) : (
                    <div className="space-y-2">
                      {summary.high_risk_assumptions.map((a, idx) => {
                        const grade = a.evidence_grade ? CAUSAL_GRADE_LABEL[a.evidence_grade] : undefined
                        return (
                          <Link
                            key={`${a.worksheet_id}-${a.param_key}-${idx}`}
                            to={`/decisions/worksheets/${encodeURIComponent(a.worksheet_id)}`}
                            className="block rounded-md border bg-bg px-3 py-2 text-xs hover:border-[var(--accent)] space-y-1"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <span className="font-medium text-fg">{a.param_label}</span>
                              <div className="flex items-center gap-1.5">
                                {a.flips_winner && (
                                  <span
                                    className="rounded px-1.5 py-0.5 text-2xs font-medium"
                                    style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
                                  >
                                    可翻转胜出方案
                                  </span>
                                )}
                                <span className="rounded border px-1.5 py-0.5 text-2xs" style={{ color: grade?.color }}>
                                  {grade?.label ?? '未验证假设'}
                                </span>
                              </div>
                            </div>
                            <div className="truncate text-2xs text-dim">{a.problem}</div>
                          </Link>
                        )
                      })}
                    </div>
                  )}
                </section>

                {/* 4. 各模型改选率与偏差概览 */}
                <section className="rounded-lg border bg-panel p-4 space-y-2.5" data-overview-override-table="">
                  <div className="flex items-center justify-between">
                    <h2 className="text-xs font-semibold text-fg">各受管模型改选率与回填表现</h2>
                    {isBuilder && (
                      <Link to="/decisions/models" className="text-2xs text-[var(--accent)] hover:underline">
                        查看校准与回放
                      </Link>
                    )}
                  </div>
                  {summary.model_override_rates.length === 0 ? (
                    <div className="rounded border bg-bg p-3 text-2xs text-faint">暂无受管决策运行统计。</div>
                  ) : (
                    <div className="overflow-x-auto rounded border bg-bg text-2xs">
                      <table className="w-full text-left">
                        <thead className="border-b bg-elev text-dim">
                          <tr>
                            <th className="px-2.5 py-1.5">受管模型</th>
                            <th className="px-2.5 py-1.5 text-right">评估数</th>
                            <th className="px-2.5 py-1.5 text-right">改选率</th>
                            <th className="px-2.5 py-1.5 text-right">漂移 / 回填</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y">
                          {summary.model_override_rates.map((m) => (
                            <tr key={m.model_id}>
                              <td className="px-2.5 py-1.5 font-medium text-fg">
                                <div>{m.title}</div>
                                <div className="mono text-faint">{m.model_id}</div>
                              </td>
                              <td className="tnum px-2.5 py-1.5 text-right text-dim">{m.total_decisions}</td>
                              <td className="tnum px-2.5 py-1.5 text-right">
                                <span
                                  style={{
                                    color: m.override_rate >= 0.3 ? 'var(--st-waiting)' : 'var(--text)',
                                    fontWeight: m.override_rate >= 0.3 ? 600 : 400,
                                  }}
                                >
                                  {(m.override_rate * 100).toFixed(0)}%
                                </span>
                                <span className="ml-1 text-faint">({m.override_count})</span>
                              </td>
                              <td className="tnum px-2.5 py-1.5 text-right text-dim">
                                <span style={{ color: m.drifted_count > 0 ? 'var(--st-failed)' : undefined }}>
                                  {m.drifted_count}
                                </span>
                                {' / '}
                                {m.outcome_count}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
