/**
 * 组合排程甘特图视图（供 DecisionDetail 在 ui_schema.visual_plugin === 'schedule_gantt' 时挂载）。
 *
 * 按产线展示工单起止时间块、换型间隙、延误标红，以及 OR-Tools CP-SAT 最优性状态与最优性差距。
 */
import { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, CalendarClock, CheckCircle2 } from 'lucide-react'
import type { DecisionOutput } from '../../api/decisions'
import { formatOptionName } from './format'

interface ScheduleTask {
  job_id: string
  line: string
  family: string
  start_hour: number
  end_hour: number
  setup_hours: number
  due_hour: number
  tardiness_hours: number
  is_tardy: boolean
  weight: number
  is_vip: boolean
  hard_deadline_hour?: number | null
}

interface OptionSchedule {
  solver_status?: string
  optimality_gap_pct?: number | null
  optimality_note?: string
  metrics?: Record<string, number>
  tasks?: ScheduleTask[]
}

const FAMILY_STYLES: Record<string, { bg: string; border: string; fg: string }> = {
  A: { bg: 'var(--st-running-soft)', border: 'var(--accent)', fg: 'var(--text)' },
  B: { bg: 'var(--st-done-soft)', border: 'var(--st-done)', fg: 'var(--text)' },
  C: { bg: 'var(--st-waiting-soft)', border: 'var(--st-waiting)', fg: 'var(--text)' },
}

export function ScheduleGanttView({
  output,
  activeOptionId,
}: {
  output: DecisionOutput
  activeOptionId?: string
}) {
  const uiSchema = (output.ui_schema ?? {}) as {
    visual_plugin?: string
    lines?: string[]
    schedule_by_option?: Record<string, OptionSchedule>
  }

  const scheduleMap = uiSchema.schedule_by_option ?? {}
  const optionIds = Object.keys(scheduleMap)
  const initialOpt =
    (activeOptionId && scheduleMap[activeOptionId] ? activeOptionId : null) ||
    (output.recommended_option_id && scheduleMap[output.recommended_option_id] ? output.recommended_option_id : null) ||
    optionIds[0] ||
    ''

  const [viewingOpt, setViewingOpt] = useState(initialOpt)

  useEffect(() => {
    if (activeOptionId && scheduleMap[activeOptionId]) {
      setViewingOpt(activeOptionId)
    }
  }, [activeOptionId, scheduleMap])

  const current = scheduleMap[viewingOpt]
  const tasks = current?.tasks ?? []
  const lines = useMemo(() => {
    if (uiSchema.lines && uiSchema.lines.length > 0) return uiSchema.lines
    return Array.from(new Set(tasks.map((t) => t.line)))
  }, [uiSchema.lines, tasks])

  const maxHour = useMemo(() => {
    const mx = tasks.reduce((acc, t) => Math.max(acc, t.end_hour, t.due_hour), 0)
    return Math.max(8, Math.ceil(mx / 2) * 2)
  }, [tasks])

  const ticks = useMemo(() => {
    const step = maxHour <= 24 ? 4 : maxHour <= 48 ? 8 : 12
    const out: number[] = []
    for (let h = 0; h <= maxHour; h += step) out.push(h)
    if (out[out.length - 1] !== maxHour) out.push(maxHour)
    return out
  }, [maxHour])

  if (uiSchema.visual_plugin !== 'schedule_gantt' || optionIds.length === 0 || !current) {
    return null
  }

  const isOptimal = current.solver_status === 'OPTIMAL'
  const isBaseline = current.solver_status === 'BASELINE'
  const tardyCount = tasks.filter((t) => t.is_tardy).length

  return (
    <section
      className="rounded-lg border bg-panel p-4 space-y-3"
      data-schedule-gantt={viewingOpt}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <CalendarClock size={14} className="text-[var(--accent)]" aria-hidden />
          <h2 className="text-xs font-semibold text-fg">多产线排程甘特图（OR-Tools CP-SAT）</h2>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {optionIds.map((oid) => {
            const optObj = output.options?.find((o) => o.option_id === oid)
            const optLabel = formatOptionName(optObj, oid)
            return (
              <button
                key={oid}
                type="button"
                className={`btn btn-xs ${viewingOpt === oid ? 'btn-primary' : 'btn-ghost'}`}
                onClick={() => setViewingOpt(oid)}
                title={`方案编号：${oid}`}
                data-gantt-option={oid}
              >
                {optLabel}
                {oid === output.recommended_option_id ? ' · 推荐' : ''}
              </button>
            )
          })}
        </div>
      </div>

      {/* 最优性证明与延误摘要条 */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-bg px-3 py-2 text-2xs">
        <div className="flex flex-wrap items-center gap-2">
          <span
            className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-semibold"
            style={{
              color: isOptimal ? 'var(--st-done)' : isBaseline ? 'var(--text-dim)' : 'var(--st-waiting)',
              background: isOptimal ? 'var(--st-done-soft)' : isBaseline ? 'var(--bg-elev)' : 'var(--st-waiting-soft)',
            }}
            data-gantt-solver-status={current.solver_status || 'UNKNOWN'}
          >
            {isOptimal ? <CheckCircle2 size={11} aria-hidden /> : <AlertTriangle size={11} aria-hidden />}
            {current.optimality_note || (isOptimal ? '已证明是最优排程' : current.solver_status)}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-3 tnum text-dim">
          <span>工单数：{tasks.length}</span>
          <span>
            延误工单：
            <strong style={{ color: tardyCount > 0 ? 'var(--st-failed)' : 'var(--st-done)' }}>
              {tardyCount}
            </strong>
          </span>
          {current.metrics?.total_changeover_hours != null && (
            <span>总换型：{current.metrics.total_changeover_hours}h</span>
          )}
          {current.metrics?.makespan_hours != null && (
            <span>总完工：{current.metrics.makespan_hours}h</span>
          )}
        </div>
      </div>

      {/* 按产线时间轴 */}
      <div className="space-y-2.5 overflow-x-auto">
        <div className="min-w-[540px] space-y-2">
          <div className="flex items-center text-2xs text-faint">
            <div className="w-20 shrink-0 pr-2 font-medium">产线</div>
            <div className="relative flex-1 h-4">
              {ticks.map((h) => (
                <span
                  key={h}
                  className="tnum absolute -translate-x-1/2"
                  style={{ left: `${(h / maxHour) * 100}%` }}
                >
                  {h}h
                </span>
              ))}
            </div>
          </div>

          {lines.map((ln) => {
            const lineTasks = tasks.filter((t) => t.line === ln)
            return (
              <div key={ln} className="flex items-center gap-0" data-gantt-line={ln}>
                <div className="w-20 shrink-0 pr-2 text-xs font-semibold text-fg mono">{ln}</div>
                <div className="relative flex-1 h-11 rounded border bg-bg overflow-hidden">
                  {ticks.map((h) => (
                    <div
                      key={h}
                      className="absolute top-0 bottom-0 border-l border-dashed border-[var(--border)] opacity-50"
                      style={{ left: `${(h / maxHour) * 100}%` }}
                    />
                  ))}
                  {lineTasks.map((t) => {
                    const leftPct = (t.start_hour / maxHour) * 100
                    const widthPct = Math.max(2.5, ((t.end_hour - t.start_hour) / maxHour) * 100)
                    const famStyle = FAMILY_STYLES[t.family] ?? FAMILY_STYLES.A
                    const bg = t.is_tardy ? 'var(--st-failed-soft)' : famStyle.bg
                    const borderColor = t.is_tardy ? 'var(--st-failed)' : famStyle.border
                    return (
                      <div
                        key={t.job_id}
                        className="absolute top-1 bottom-1 flex flex-col justify-center overflow-hidden rounded border px-1.5 text-2xs leading-tight"
                        style={{
                          left: `${leftPct}%`,
                          width: `${widthPct}%`,
                          background: bg,
                          borderColor,
                          color: t.is_tardy ? 'var(--st-failed)' : famStyle.fg,
                        }}
                        title={`${t.job_id}（产品族 ${t.family}${t.is_vip ? ' · VIP' : ''}）| ${t.start_hour}h–${t.end_hour}h | 交期 ${t.due_hour}h${t.setup_hours > 0 ? ` | 换型 ${t.setup_hours}h` : ''}${t.is_tardy ? ` | 延误 ${t.tardiness_hours}h` : ' | 准时'}`}
                        data-gantt-task={t.job_id}
                        data-gantt-tardy={t.is_tardy ? 'true' : 'false'}
                      >
                        <div className="flex items-center justify-between gap-1 truncate font-semibold mono">
                          <span className="truncate">{t.job_id}</span>
                          {t.is_vip && <span className="shrink-0">VIP</span>}
                        </div>
                        <div className="truncate text-[10px] opacity-80 tnum">
                          {t.start_hour}–{t.end_hour}h{t.is_tardy ? ` (+${t.tardiness_hours}h)` : ''}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )
          })}
        </div>
      </div>

      {/* 图例说明 */}
      <div className="flex flex-wrap items-center gap-3 pt-1 text-2xs text-faint">
        <span className="inline-flex items-center gap-1">
          <span className="inline-block h-2.5 w-2.5 rounded-sm border" style={{ background: 'var(--st-running-soft)', borderColor: 'var(--accent)' }} />
          产品族 A
        </span>
        <span className="inline-flex items-center gap-1">
          <span className="inline-block h-2.5 w-2.5 rounded-sm border" style={{ background: 'var(--st-done-soft)', borderColor: 'var(--st-done)' }} />
          产品族 B
        </span>
        <span className="inline-flex items-center gap-1">
          <span className="inline-block h-2.5 w-2.5 rounded-sm border" style={{ background: 'var(--st-waiting-soft)', borderColor: 'var(--st-waiting)' }} />
          产品族 C
        </span>
        <span className="inline-flex items-center gap-1">
          <span className="inline-block h-2.5 w-2.5 rounded-sm border" style={{ background: 'var(--st-failed-soft)', borderColor: 'var(--st-failed)' }} />
          延误工单（红色高亮）
        </span>
      </div>
    </section>
  )
}
