/**
 * 决策主页最近推演工作表与最近受管决策双栏列表（供 DecisionsHome 复用）。
 */
import { Link } from 'react-router-dom'
import { FlaskConical, Scale } from 'lucide-react'
import type { DecisionRecord, Worksheet } from '../../api/decisions'
import { EmptyState, Spinner } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { APPROVAL_STATUS_META, AUTONOMY_META, DECISION_STATUS_META } from './format'

export function RecentDecisionLists({
  loading,
  worksheets,
  records,
}: {
  loading: boolean
  worksheets: Worksheet[]
  records: DecisionRecord[]
}) {
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <section className="rounded-lg border bg-panel p-3.5 space-y-2.5" data-recent-worksheets="">
        <div className="flex items-center justify-between">
          <h2 className="flex items-center gap-1.5 text-xs font-semibold text-fg">
            <FlaskConical size={13} className="text-[var(--accent)]" aria-hidden />
            最近假设推演工作表（探索路径）
          </h2>
          <span className="text-2xs text-faint">{worksheets.length} 份</span>
        </div>

        {loading ? (
          <div className="flex items-center gap-2 py-4 text-xs text-faint">
            <Spinner size={12} /> 正在载入…
          </div>
        ) : worksheets.length === 0 ? (
          <EmptyState
            icon={<FlaskConical size={22} />}
            title="尚无假设推演工作表"
            body="在上方输入开放式目标（如产线产能权衡或提升客流量），即可立刻生成假设推演工作表。"
          />
        ) : (
          <ul className="divide-y">
            {worksheets.slice(0, 6).map((ws) => (
              <li key={ws.worksheet_id} className="py-2 first:pt-0 last:pb-0">
                <Link
                  to={`/decisions/worksheets/${encodeURIComponent(ws.worksheet_id)}`}
                  className="group flex items-start justify-between gap-2 rounded p-1.5 hover:bg-hover"
                >
                  <div className="min-w-0 space-y-0.5">
                    <div className="truncate text-xs font-medium text-fg group-hover:text-[var(--accent)]">
                      {ws.problem}
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 text-2xs text-faint">
                      {ws.build_status === 'failed' ? (
                        <span
                          className="rounded px-1.5 py-0.5 font-medium"
                          style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                          data-worksheet-status="failed"
                        >
                          建模未成功
                        </span>
                      ) : (
                        <>
                          <span>{ws.parameters?.length ?? 0} 个参数</span>
                          <span>·</span>
                          <span>{ws.options?.length ?? 0} 个方案</span>
                          {ws.template_mode && (
                            <span
                              className="rounded px-1.5 py-0.5 font-medium"
                              style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
                              data-worksheet-status="template"
                            >
                              示例框架
                            </span>
                          )}
                        </>
                      )}
                      {ws.promoted_model_id && (
                        <span className="rounded bg-[var(--st-done-soft)] px-1 text-[var(--st-done)]">
                          已升级模型
                        </span>
                      )}
                    </div>
                  </div>
                  <span className="shrink-0 text-2xs text-faint">
                    {formatDateTime(ws.updated_at || ws.created_at)}
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="rounded-lg border bg-panel p-3.5 space-y-2.5" data-recent-decisions="">
        <div className="flex items-center justify-between">
          <h2 className="flex items-center gap-1.5 text-xs font-semibold text-fg">
            <Scale size={13} className="text-[var(--accent)]" aria-hidden />
            最近受管决策记录（审批闭环）
          </h2>
          <Link to="/apps?tab=inbox" className="text-2xs text-[var(--accent)] hover:underline">
            待办收件箱 →
          </Link>
        </div>

        {loading ? (
          <div className="flex items-center gap-2 py-4 text-xs text-faint">
            <Spinner size={12} /> 正在载入…
          </div>
        ) : records.length === 0 ? (
          <EmptyState
            icon={<Scale size={22} />}
            title="尚无受管决策评估记录"
            body="从下方选择任一已发布受管模型即可发起确定性评估与审批闭环。"
          />
        ) : (
          <ul className="divide-y">
            {records.slice(0, 6).map((rec) => {
              const st = DECISION_STATUS_META[rec.status] ?? DECISION_STATUS_META.RECOMMENDED
              const ap =
                APPROVAL_STATUS_META[(rec.approval_status as keyof typeof APPROVAL_STATUS_META) || 'not_submitted']
                ?? APPROVAL_STATUS_META.not_submitted
              const autoLabel = AUTONOMY_META[rec.autonomy_level]?.label ?? rec.autonomy_level
              return (
                <li key={rec.decision_id} className="py-2 first:pt-0 last:pb-0">
                  <Link
                    to={`/decisions/${encodeURIComponent(rec.decision_id)}`}
                    className="group flex items-start justify-between gap-2 rounded p-1.5 hover:bg-hover"
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="truncate text-xs font-medium text-fg group-hover:text-[var(--accent)]">
                        {rec.trigger_event || rec.model_id || rec.decision_id}
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5 text-2xs">
                        <span
                          className="rounded px-1.5 py-0.5 font-medium"
                          style={{ color: st.color, background: st.bg }}
                        >
                          {st.label}
                        </span>
                        <span
                          className="rounded px-1.5 py-0.5"
                          style={{ color: ap.color, background: ap.bg }}
                        >
                          {ap.label}
                        </span>
                        <span className="text-faint">{autoLabel}</span>
                      </div>
                    </div>
                    <span className="shrink-0 text-2xs text-faint">
                      {formatDateTime(rec.created_at)}
                    </span>
                  </Link>
                </li>
              )
            })}
          </ul>
        )}
      </section>
    </div>
  )
}
