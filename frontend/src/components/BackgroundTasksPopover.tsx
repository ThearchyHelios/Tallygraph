/**
 * 左侧全局导航栏底部的「后台任务中心」弹出面板。
 *
 * 复用与 Telemetry 一致的键盘/无障碍交互（aria-haspopup、焦点管理、Esc 归还焦点、IME 防误触），
 * 实时展示全平台 12 类服务端后台解耦作业，支持按进行中/已结束筛选、一键直达结果页或显式取消。
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Activity, CheckCircle2, ExternalLink, RefreshCw, Square, X, XCircle } from 'lucide-react'
import clsx from 'clsx'
import { useBackgroundTasks, type BackgroundTaskItem } from '../store/backgroundTasks'
import { Spinner, isComposing, toast } from './ui'
import { formatRelative } from '../lib/format'

const STATUS_META: Record<
  BackgroundTaskItem['status'],
  { label: string; color: string; bg: string }
> = {
  queued: { label: '排队中', color: 'var(--st-queued)', bg: 'var(--st-queued-soft)' },
  running: { label: '后台执行中', color: 'var(--st-running)', bg: 'var(--st-running-soft)' },
  succeeded: { label: '已完成', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  failed: { label: '失败', color: 'var(--st-failed)', bg: 'var(--st-failed-soft)' },
  cancelled: { label: '已取消', color: 'var(--st-cancelled)', bg: 'var(--st-cancelled-soft)' },
  interrupted: { label: '已中断', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
}

const CATEGORY_LABEL: Record<BackgroundTaskItem['category'], string> = {
  decision: '企业决策',
  platform: '平台任务',
  ontology: '业务本体',
  workflow: '工作流',
  chat: '问数据',
  data: '数据目录',
  ledger: '口径',
  eval: '评测',
}

type FilterTab = 'all' | 'active' | 'done'

export function BackgroundTasksPopover() {
  const navigate = useNavigate()
  const { tasks, activeCount, loading, popoverOpen: open, setPopoverOpen: setOpen, refresh, cancelTask } = useBackgroundTasks()
  const [filter, setFilter] = useState<FilterTab>('all')
  const [cancellingId, setCancellingId] = useState<string | null>(null)
  const rootRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const panelRef = useRef<HTMLDivElement>(null)

  const closePanel = (refocus = false) => {
    setOpen(false)
    if (refocus) triggerRef.current?.focus()
  }

  useEffect(() => {
    void refresh()
  }, [refresh])

  useEffect(() => {
    const intervalMs = activeCount > 0 || open ? 2500 : 25000
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh()
    }, intervalMs)
    return () => window.clearInterval(timer)
  }, [activeCount, open, refresh])

  const prevOpenRef = useRef(open)

  useEffect(() => {
    const wasOpen = prevOpenRef.current
    prevOpenRef.current = open
    if (!open) {
      if (wasOpen && panelRef.current?.contains(document.activeElement)) {
        triggerRef.current?.focus()
      }
      return
    }
    void refresh()
    panelRef.current?.focus({ preventScroll: true })
    const onDocClick = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false)
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !isComposing(e)) {
        e.stopPropagation()
        closePanel(true)
        return
      }
      if (e.key === 'Tab' && panelRef.current) {
        const focusables = Array.from(
          panelRef.current.querySelectorAll<HTMLElement>(
            'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
          ),
        )
        if (focusables.length === 0) return
        const first = focusables[0]
        const last = focusables[focusables.length - 1]
        if (e.shiftKey && (document.activeElement === first || document.activeElement === panelRef.current)) {
          e.preventDefault()
          last.focus()
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault()
          first.focus()
        }
      }
    }
    window.addEventListener('mousedown', onDocClick)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('mousedown', onDocClick)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [open, setOpen, refresh])

  const activeInList = useMemo(
    () => tasks.filter((t) => t.status === 'queued' || t.status === 'running').length,
    [tasks],
  )
  const doneInList = useMemo(() => Math.max(0, tasks.length - activeInList), [tasks.length, activeInList])

  const filteredTasks = useMemo(() => {
    if (filter === 'active') return tasks.filter((t) => t.status === 'queued' || t.status === 'running')
    if (filter === 'done') return tasks.filter((t) => t.status !== 'queued' && t.status !== 'running')
    return tasks
  }, [tasks, filter])

  const handleCancel = async (item: BackgroundTaskItem) => {
    setCancellingId(item.id)
    try {
      await cancelTask(item)
      toast.ok(`已取消后台任务「${item.title}」`)
    } catch (e) {
      toast.error(e)
    } finally {
      setCancellingId(null)
    }
  }

  return (
    <div ref={rootRef} className="relative flex items-center justify-center">
      <button
        ref={triggerRef}
        type="button"
        onClick={() => {
          const next = !open
          setOpen(next)
          if (next) void refresh()
        }}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-label={activeCount > 0 ? `后台任务中心（${activeCount} 项运行中）` : '后台任务中心'}
        title={activeCount > 0 ? `后台任务：${activeCount} 项执行中（Alt+J）` : '后台任务中心（Alt+J）'}
        data-bg-tasks-trigger=""
        className={clsx(
          'relative flex h-8 w-8 items-center justify-center rounded-lg border transition-colors outline-none',
          '[@media(max-height:720px)]:h-7 [@media(max-height:720px)]:w-7',
          'focus-visible:ring-2 focus-visible:ring-[var(--accent)]',
          open
            ? 'border-[var(--accent)] bg-accent-soft text-[var(--accent)]'
            : activeCount > 0
              ? 'border-[var(--st-running)]/40 bg-[var(--st-running-soft)] text-[var(--st-running)]'
              : 'border-transparent text-dim hover:bg-hover hover:text-fg',
        )}
      >
        {activeCount > 0 ? <Spinner size={14} /> : <Activity size={14} aria-hidden />}
        {activeCount > 0 && (
          <span
            className="tnum absolute -right-1 -top-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-accent-solid px-1 text-2xs font-semibold leading-none text-on-accent ring-2 ring-[var(--bg-panel)]"
            data-bg-tasks-badge={activeCount}
          >
            {activeCount > 9 ? '9+' : activeCount}
          </span>
        )}
      </button>

      {open && (
        <div
          ref={panelRef}
          role="dialog"
          aria-label="后台任务中心"
          tabIndex={-1}
          data-bg-tasks-panel=""
          onKeyDown={(e) => {
            if (e.key === 'Escape' && !isComposing(e)) {
              e.stopPropagation()
              closePanel(true)
            }
          }}
          className="fade-up absolute bottom-0 left-full z-50 ml-2 flex max-h-[calc(100vh-48px)] w-[380px] max-w-[calc(100vw-80px)] flex-col rounded-xl border bg-panel shadow-elev-3 outline-none"
        >
          <div className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-2.5">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
              <Activity size={13} className="text-[var(--accent)]" aria-hidden />
              后台任务中心
              {activeCount > 0 && (
                <span className="rounded-full bg-[var(--st-running-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-running)]">
                  {activeCount} 项进行中
                </span>
              )}
            </div>
            <div className="flex items-center gap-1">
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => { if (!loading) void refresh() }}
                aria-disabled={loading}
                aria-label="刷新后台任务"
              >
                <RefreshCw size={11} className={clsx(loading && 'animate-spin')} aria-hidden />
              </button>
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => closePanel(true)}
                aria-label="关闭后台任务中心"
              >
                <X size={12} aria-hidden />
              </button>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1 border-b px-3 py-1.5 text-2xs">
            {(
              [
                { key: 'all', label: `全部（${tasks.length}）` },
                { key: 'active', label: `进行中（${Math.max(activeCount, activeInList)}）` },
                { key: 'done', label: `已结束（${doneInList}）` },
              ] as const
            ).map((tab) => (
              <button
                key={tab.key}
                type="button"
                onClick={() => setFilter(tab.key)}
                className={clsx(
                  'rounded px-2 py-0.5 transition-colors',
                  filter === tab.key
                    ? 'bg-accent-soft font-medium text-[var(--accent)]'
                    : 'text-dim hover:bg-hover hover:text-fg',
                )}
              >
                {tab.label}
              </button>
            ))}
          </div>

          <div className="min-h-0 flex-1 space-y-2 overflow-y-auto p-2.5 text-2xs">
            <p className="rounded border bg-elev px-2.5 py-1.5 leading-relaxed text-dim">
              后台任务独立于浏览器页面执行；刷新或切页不会中断运算，完成后将自动提醒并可直达结果页。
            </p>
            {filteredTasks.length === 0 ? (
              <div className="rounded border border-dashed bg-bg px-3 py-6 text-center text-faint">
                {filter === 'active'
                  ? '当前没有正在运行的后台任务。'
                  : filter === 'done'
                    ? '暂无近期已结束的后台任务记录。'
                    : '当前暂无后台执行中或近期完成的任务。'}
              </div>
            ) : (
              filteredTasks.slice(0, 16).map((t) => {
                const sm = STATUS_META[t.status] ?? STATUS_META.running
                const running = t.status === 'queued' || t.status === 'running'
                return (
                  <div key={t.id} className="space-y-1.5 rounded-lg border bg-bg p-2.5" data-bg-task-item={t.id}>
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span className="shrink-0 rounded bg-elev px-1 py-0.5 text-2xs text-faint">
                            {CATEGORY_LABEL[t.category] ?? '任务'}
                          </span>
                          <span className="truncate font-medium text-fg">{t.title}</span>
                        </div>
                        <div className="mt-0.5 truncate text-faint">{t.phase || sm.label}</div>
                      </div>
                      <span
                        className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 font-medium"
                        style={{ color: sm.color, background: sm.bg }}
                      >
                        {t.status === 'succeeded' && <CheckCircle2 size={10} aria-hidden />}
                        {t.status === 'failed' && <XCircle size={10} aria-hidden />}
                        {sm.label}
                      </span>
                    </div>

                    {running && (
                      <div className="space-y-0.5">
                        <div className="h-1.5 w-full overflow-hidden rounded-full bg-hover">
                          <div
                            className="h-full rounded-full bg-[var(--accent)] transition-[width] duration-300"
                            style={{ width: `${Math.max(8, t.progressPct)}%` }}
                          />
                        </div>
                        <div className="tnum flex items-center justify-between text-faint">
                          <span>{t.totalItems ? `${t.doneItems ?? 0} / ${t.totalItems}` : `${t.progressPct}%`}</span>
                          <span>{formatRelative(t.createdAt)}</span>
                        </div>
                      </div>
                    )}

                    <div className="flex items-center justify-between gap-2 pt-0.5">
                      <span className="text-faint">{!running ? formatRelative(t.finishedAt || t.createdAt) : ''}</span>
                      <div className="flex items-center gap-1.5">
                        {t.cancellable && (
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost text-[var(--st-failed)]"
                            aria-disabled={cancellingId === t.id}
                            onClick={() => { if (cancellingId !== t.id) void handleCancel(t) }}
                          >
                            {cancellingId === t.id ? <Spinner size={10} /> : <Square size={10} aria-hidden />} 取消
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn btn-xs"
                          onClick={() => {
                            closePanel(false)
                            navigate(t.href)
                          }}
                        >
                          <ExternalLink size={10} aria-hidden /> 查看
                        </button>
                      </div>
                    </div>
                  </div>
                )
              })
            )}
            {filteredTasks.length > 16 && (
              <div className="pt-1 text-center text-faint">
                仅展示最近 16 条（共 {filteredTasks.length} 条记录）
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
