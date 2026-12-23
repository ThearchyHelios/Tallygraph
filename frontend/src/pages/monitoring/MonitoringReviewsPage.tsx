import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ClipboardCheck, Flag } from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type { ReviewRecord } from '../../api/monitoring'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { MonitoringLayout } from './MonitoringLayout'
import { atLeast, useAuth } from '../../store/auth'
import { CaseReviewPanel } from './CaseReviewPanel'
import { IncidentStateBadge } from './MonitoringCharts'

const ACTION_LABELS: Record<string, string> = {
  confirm: '确认分析结论',
  reject: '驳回解释',
  ack: '受理复核',
  resolve: '处置关闭',
  reopen: '重新打开',
  close: '关闭事件',
}

export function MonitoringReviewsPage() {
  const me = useAuth(s => s.me)
  const [items, setItems] = useState<ReviewRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [actionFilter, setActionFilter] = useState('')
  const [dataIssueOnly, setDataIssueOnly] = useState(false)
  const requestId = useRef(0)

  const load = useCallback(async () => {
    const sequence = ++requestId.current
    setLoading(true)
    setItems([])
    try {
      const res = await monitoringApi.listReviews({
        action: actionFilter || undefined,
        data_issue_only: dataIssueOnly || undefined,
        limit: 100,
      })
      if (sequence === requestId.current) setItems(res.items)
    } catch (e) {
      if (sequence === requestId.current) toast.error(e)
    } finally {
      if (sequence === requestId.current) setLoading(false)
    }
  }, [actionFilter, dataIssueOnly])

  useEffect(() => {
    void load()
    const refresh = () => {
      if (document.hidden) {
        requestId.current++
        setItems([])
      } else void load()
    }
    document.addEventListener('visibilitychange', refresh)
    return () => { requestId.current++; document.removeEventListener('visibilitychange', refresh) }
  }, [load])

  return (
    <MonitoringLayout
      title="智能监控 · 人工复核与反馈记录"
      subtitle="沉淀现场确认、驳回意见、数据质量问题标记与改善措施，供评测与历史经验检索（不自动修改生产公式）"
      hasDemoData={items.some((i) => i.watch_name.startsWith('[合成演示]'))}
      onRefresh={() => void load()}
    >
      <div className="flex flex-col gap-4">
        {me && (me.mode === 'off' || me.verified) && atLeast(me, 'builder') && (
          <CaseReviewPanel key={JSON.stringify([me.mode, me.username, me.role, me.groups])} onSaved={() => void load()} />
        )}
        <section className="flex flex-wrap items-center gap-3 rounded-xl border bg-panel p-3.5 text-xs">
          <select
            className="field h-7 w-36 text-xs"
            value={actionFilter}
            onChange={(e) => setActionFilter(e.target.value)}
          >
            <option value="">全部复核动作</option>
            <option value="confirm">确认分析结论</option>
            <option value="reject">驳回解释</option>
            <option value="ack">受理复核</option>
            <option value="resolve">处置关闭</option>
            <option value="reopen">重新打开</option>
          </select>
          <label className="inline-flex items-center gap-2 text-xs text-fg">
            <input
              type="checkbox"
              checked={dataIssueOnly}
              onChange={(e) => setDataIssueOnly(e.target.checked)}
            />
            仅看标记为「数据/口径问题」的反馈
          </label>
          <span className="ml-auto text-2xs text-faint tnum">共 {items.length} 条结构化复核记录</span>
        </section>

        <section className="rounded-xl border bg-panel">
          {loading ? (
            <div className="flex h-48 items-center justify-center gap-2 text-xs text-dim">
              <Spinner size={14} />
              加载复核记录…
            </div>
          ) : items.length === 0 ? (
            <div className="p-10 text-center text-xs text-dim">
              <ClipboardCheck size={20} className="mx-auto mb-2 text-faint" />
              暂无人工复核记录。您可以在「异常中心 → 归因详情」中提交现场复核意见。
            </div>
          ) : (
            <div className="divide-y">
              {items.map((r) => (
                <div key={r.event_id} className="p-4 hover:bg-hover/30">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span
                        className="rounded px-2 py-0.5 text-2xs font-semibold"
                        style={{
                          background: 'color-mix(in srgb, var(--accent) 14%, transparent)',
                          color: 'var(--accent)',
                        }}
                      >
                        {ACTION_LABELS[r.action] ?? r.action}
                      </span>
                      <Link
                        to={`/monitoring/incidents/${r.incident_id}`}
                        className="text-sm font-semibold text-fg hover:text-accent"
                      >
                        {r.incident_title}
                      </Link>
                      <IncidentStateBadge state={r.incident_state} />
                      {r.data_issue_flag && (
                        <span
                          className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-2xs font-medium text-[var(--warn)]"
                          style={{ background: 'color-mix(in srgb, var(--warn) 14%, transparent)' }}
                        >
                          <Flag size={11} />
                          数据/口径问题
                        </span>
                      )}
                    </div>
                    <span className="text-2xs text-faint">
                      {r.actor} · {formatDateTime(r.created_at)}
                    </span>
                  </div>

                  <div className="mt-2 grid grid-cols-1 gap-2 text-xs md:grid-cols-3">
                    <div className="rounded bg-elev/40 p-2.5">
                      <div className="text-[11px] text-faint">复核意见</div>
                      <div className="mt-0.5 text-fg">{r.reason || '—'}</div>
                    </div>
                    <div className="rounded bg-elev/40 p-2.5">
                      <div className="text-[11px] text-faint">现场补充原因</div>
                      <div className="mt-0.5 text-fg">{r.root_cause_note || '—'}</div>
                    </div>
                    <div className="rounded bg-elev/40 p-2.5">
                      <div className="text-[11px] text-faint">改善措施</div>
                      <div className="mt-0.5 text-accent">{r.improvement_action || '—'}</div>
                    </div>
                  </div>

                  {r.evidence_refs.length > 0 && (
                    <div className="mt-2 flex flex-wrap items-center gap-1.5 text-2xs">
                      <span className="text-faint">附带证据：</span>
                      {r.evidence_refs.map((ref) => (
                        <span key={ref} className="mono rounded border bg-elev px-1.5 py-0.5 text-[11px] text-dim">
                          {ref}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </MonitoringLayout>
  )
}
