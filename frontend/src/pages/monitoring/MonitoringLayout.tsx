import type { ReactNode } from 'react'
import { NavLink, useLocation } from 'react-router-dom'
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
  SlidersHorizontal,
  Trash2,
} from 'lucide-react'
import { atLeast, loginOn, useAuth } from '../../store/auth'
import { RuntimeSnapshotExport } from './RuntimeSnapshotExport'

const PRIMARY = [
  { to: '/monitoring/incidents', label: '待处理', icon: AlertTriangle },
  { to: '/monitoring/watches', label: '我的监控', icon: Radar },
  { to: '/monitoring', label: '经营概览', icon: Activity },
]
const REVIEWS = { to: '/monitoring/reviews', label: '复核记录', icon: ClipboardCheck }
const ANALYSIS = { to: '/monitoring/attribution', label: '归因分析', icon: GitBranch }
const REPORTS = { to: '/monitoring/reports', label: '分析周报', icon: FileBarChart2 }
const PLANS = { to: '/monitoring/plans', label: '归因方案', icon: Network }
const MAINTENANCE = { to: '/monitoring/maintenance', label: '批量维护', icon: SlidersHorizontal }

function MonitoringNavigation({ isBuilder }: { isBuilder: boolean }) {
  const section = useLocation().pathname.split('/')[2]
  const group = !section || section === 'reports' ? '/monitoring'
    : ['watches', 'plans', 'maintenance'].includes(section) ? '/monitoring/watches'
    : '/monitoring/incidents'
  const links = group === '/monitoring' ? [REPORTS, REVIEWS]
    : group === '/monitoring/watches' ? isBuilder ? [ANALYSIS, PLANS, MAINTENANCE] : [ANALYSIS]
    : [ANALYSIS, REVIEWS]

  return (
    <nav aria-label="智能监控子导航" className="mx-auto flex max-w-[1360px] flex-wrap items-center justify-between gap-x-3 px-5">
      <div role="group" aria-label="日常监控" className="flex gap-1">
        {PRIMARY.map(({to, icon: Icon, label}) => (
          <NavLink key={to} to={to} end={to === '/monitoring'}
            className={clsx('inline-flex items-center gap-1.5 whitespace-nowrap border-b-2 px-2 py-2 text-xs font-medium sm:px-3',
              group === to ? 'border-[var(--accent)] text-fg' : 'border-transparent text-dim hover:text-fg')}>
            <Icon size={13} />
            {label}
          </NavLink>
        ))}
      </div>
      <div role="group" aria-label="相关工具" className="flex flex-wrap gap-1 py-1">
        {links.map(({to, icon: Icon, label}) => (
          <NavLink key={to} to={to} className={({isActive}) =>
            clsx('inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs hover:bg-hover hover:text-fg',
              isActive ? 'bg-elev text-fg' : 'text-dim')}>
            <Icon size={12} />
            {label}
          </NavLink>
        ))}
      </div>
    </nav>
  )
}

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
  const isBuilder = !!me && (me.mode === 'off' || me.verified) && atLeast(me, 'builder')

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

        <MonitoringNavigation isBuilder={isBuilder} />
      </header>

      {/* Main Scrollable Content */}
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-[1360px] px-5 py-5">{children}</div>
      </div>
    </div>
  )
}
