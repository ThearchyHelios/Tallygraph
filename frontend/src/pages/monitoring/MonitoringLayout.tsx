import type { ReactNode } from 'react'
import { NavLink } from 'react-router-dom'
import clsx from 'clsx'
import {
  Activity,
  AlertTriangle,
  ClipboardCheck,
  FileBarChart2,
  GitBranch,
  Network,
  Radar,
  RefreshCw,
  Sparkles,
  Trash2,
} from 'lucide-react'
import { atLeast, loginOn, useAuth } from '../../store/auth'
import { RuntimeSnapshotExport } from './RuntimeSnapshotExport'

const SUB_TABS = [
  { to: '/monitoring', end: true, label: '经营简报', icon: Activity },
  { to: '/monitoring/watches', end: false, label: '指标跟踪', icon: Radar },
  { to: '/monitoring/incidents', end: false, label: '异常中心', icon: AlertTriangle },
  { to: '/monitoring/plans', end: false, label: '归因方案', icon: Network },
  { to: '/monitoring/attribution', end: false, label: '归因分析', icon: GitBranch },
  { to: '/monitoring/reviews', end: false, label: '复核记录', icon: ClipboardCheck },
  { to: '/monitoring/reports', end: false, label: '分析周报', icon: FileBarChart2 },
]

export function MonitoringLayout({
  title,
  subtitle,
  actions,
  hasDemoData,
  demoBusy = false,
  onInitDemo,
  onResetDemo,
  onRefresh,
  rechecking = false,
  children,
}: {
  title: string
  subtitle?: string
  actions?: ReactNode
  hasDemoData?: boolean
  demoBusy?: boolean
  onInitDemo?: () => void
  onResetDemo?: () => void
  onRefresh?: () => void
  rechecking?: boolean
  children: ReactNode
}) {
  const me = useAuth((s) => s.me)
  const isBuilder = !loginOn(me) || atLeast(me, 'builder')

  return (
    <div inert={rechecking} aria-busy={rechecking}
      className={clsx('flex h-full flex-col overflow-hidden bg-bg', rechecking && 'invisible')}>
      {/* Top Header & Sub-Navigation */}
      <header className="shrink-0 border-b bg-panel">
        <div className="mx-auto flex max-w-[1360px] flex-wrap items-center justify-between gap-3 px-5 py-3">
          <div className="flex min-w-0 items-center gap-3">
            <div
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg"
              style={{
                background: 'color-mix(in srgb, var(--accent) 16%, transparent)',
                color: 'var(--accent)',
              }}
            >
              <Activity size={17} />
            </div>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="truncate text-base font-semibold tracking-tight text-fg">{title}</h1>
                {hasDemoData && (
                  <span
                    className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-2xs font-medium"
                    style={{
                      background: 'color-mix(in srgb, var(--accent) 12%, transparent)',
                      color: 'var(--accent)',
                    }}
                  >
                    <Sparkles size={11} />
                    含隔离合成演示数据 · 静默观察
                  </span>
                )}
              </div>
              {subtitle && <p className="truncate text-xs text-dim">{subtitle}</p>}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {me && (me.mode === 'off' || me.verified) && atLeast(me, 'admin') && (
              <RuntimeSnapshotExport key={`${me.mode}:${me.username}`} loginEnabled={loginOn(me)} />
            )}
            {onRefresh && (
              <button type="button" className="btn btn-sm btn-ghost" onClick={onRefresh} title="刷新数据">
                <RefreshCw size={13} />
                刷新
              </button>
            )}
            {isBuilder && hasDemoData && onResetDemo && (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                disabled={demoBusy}
                onClick={onResetDemo}
                title="仅清理 [合成演示] 隔离数据，不影响真实业务数据"
              >
                <Trash2 size={13} />
                重置演示
              </button>
            )}
            {isBuilder && !hasDemoData && onInitDemo && (
              <button
                type="button"
                className="btn btn-sm"
                disabled={demoBusy}
                onClick={onInitDemo}
              >
                <Sparkles size={13} />
                {demoBusy ? '初始化中…' : '加载双行业合成演示'}
              </button>
            )}
            {actions}
          </div>
        </div>

        {/* Sub-Nav Bar */}
        <nav aria-label="智能监控子导航" className="mx-auto flex max-w-[1360px] gap-1 overflow-x-auto px-5">
          {SUB_TABS.map((tab) => {
            if (tab.to === '/monitoring/plans' && !isBuilder) return null
            const Icon = tab.icon
            return (
              <NavLink
                key={tab.to}
                to={tab.to}
                end={tab.end}
                className={({ isActive }) =>
                  clsx(
                    'inline-flex shrink-0 items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium transition-colors',
                    isActive
                      ? 'border-[var(--accent)] text-fg'
                      : 'border-transparent text-dim hover:text-fg',
                  )
                }
              >
                <Icon size={13} />
                {tab.label}
              </NavLink>
            )
          })}
        </nav>
      </header>

      {/* Main Scrollable Content */}
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-[1360px] px-5 py-5">{children}</div>
      </div>
    </div>
  )
}
