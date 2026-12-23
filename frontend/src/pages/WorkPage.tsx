import { useState } from 'react'
import { Link } from 'react-router-dom'
import {
  ArrowRight, BellRing, ClipboardList, Database, FileCheck2, Inbox, RefreshCw, Settings,
  SlidersHorizontal, Workflow, type LucideIcon,
} from 'lucide-react'
import { businessDefinitions } from '../api/businessDefinitions'
import { definitionRequests, operations, statusLabels } from '../api/definitionRequests'
import { modelingApi } from '../api/modeling'
import { monitoringApi } from '../api/monitoring'
import { tasks } from '../api/tasks'
import { canBrowseDefinitions } from '../components/shellCommands'
import { PageHeader, Skeleton } from '../components/ui'
import { formatDateTime } from '../lib/format'
import { atLeast, usePrincipal } from '../store/auth'
import { useLoad } from './apps/shared'

type Item = { to: string; title: string; detail: string }
type Queue = { rows: Item[]; summary: string }

async function inbox(signal: AbortSignal): Promise<Queue> {
  const {items} = await tasks.list({assigned: 'me', status: 'pending', limit: 4}, {signal})
  return {
    summary: items.length ? '派给我的事项' : '暂时没有派给你的待办。',
    rows: items.map(t => ({
      to: '/apps/inbox/' + encodeURIComponent(t.id), title: t.title,
      detail: [t.instance_title || t.app_name, t.due_at && '截止 ' + formatDateTime(t.due_at)].filter(Boolean).join(' · ') || '查看待办',
    })),
  }
}

async function incidents(): Promise<Queue> {
  const {summary_counts: counts, top_incidents} = await monitoringApi.getBriefing()
  return {
    summary: counts.total_watches
      ? '跟踪中 ' + counts.open_incident_count + ' 项 · 待复核 ' + counts.pending_review_count + ' 项'
      : '还没有跟踪任务。可先新建监控，核对规则后再启用。',
    rows: top_incidents.map(i => ({
      to: '/monitoring/incidents/' + encodeURIComponent(i.id), title: i.summary_title || i.watch_name || '查看异常',
      detail: [i.latest_period, i.scope_label, i.needs_review ? '待复核' : i.metric_recovered ? '已恢复' : '跟踪中']
        .filter(Boolean).join(' · '),
    })),
  }
}

async function guidance(): Promise<Queue> {
  const {items} = await businessDefinitions.index([])
  const pending = items.filter(i => i.pending)
  return {
    summary: pending.length ? pending.length + ' 份口径有待审核建议' : '没有待审核的口径建议。',
    rows: pending.map(i => ({
      to: '/metrics?pending=1&action=maintain&ref=' + encodeURIComponent(i.ref), title: i.name,
      detail: [i.caption, '版本 ' + i.edition, i.revision_number && '修订 ' + i.revision_number].filter(Boolean).join(' · '),
    })),
  }
}

async function requests(): Promise<Queue> {
  const {items} = await definitionRequests.list()
  const pending = items.filter(i => i.status === 'submit' || i.status === 'approve')
  return {
    summary: pending.length ? pending.length + ' 项申请待审核或处理' : '暂无待处理的申请。可在全部申请里查看结果或申请恢复。',
    rows: pending.map(i => ({
      to: '/metrics?request=' + encodeURIComponent(i.id), title: operations[i.operation] + ' · ' + i.name,
      detail: [i.caption, '版本 ' + i.edition, i.stale ? '原口径已变化' : statusLabels[i.status]].filter(Boolean).join(' · '),
    })),
  }
}

async function confirmations(): Promise<Queue> {
  const {items} = await modelingApi.listWorkspaces()
  const rows = items.filter(w => w.status === 'awaiting_confirmation' || w.status === 'verified')
    .map(w => {
      const questions = w.status === 'awaiting_confirmation'
      const params = new URLSearchParams({ws: w.id, tab: questions ? 'questions' : 'verify'})
      return {to: '/modeling?' + params, title: w.name, detail: questions ? '确认业务问题' : '核对试算结果'}
    })
  return {
    summary: rows.length ? '近期工作区中需要核对的内容' : '近期工作区暂无待确认或待核对事项。',
    rows,
  }
}

function WorkList({title, icon: Icon, to, load}: {
  title: string; icon: LucideIcon; to: string; load: (signal: AbortSignal) => Promise<Queue>
}) {
  const {data, error, loading, reload} = useLoad(load, [])
  return <section className="min-w-0 rounded-xl border bg-panel" aria-label={title}>
    <div className="flex items-center gap-2 px-4 pt-4">
      <Icon size={16} className="shrink-0 text-accent" aria-hidden />
      <h2 className="min-w-0 flex-1 text-sm font-semibold">{title}</h2>
      <Link to={to} className="shrink-0 text-xs text-accent hover:underline">查看全部</Link>
    </div>
    {error ? <div role="alert" className="flex flex-wrap items-center gap-2 p-4 text-xs">
      暂时无法读取，请检查权限或网络。
      <button type="button" className="btn btn-xs" disabled={loading} onClick={() => void reload()}>重试</button>
    </div> : !data ? <div className="p-4"><Skeleton rows={2} /></div> : <>
      <p className="px-4 pb-3 pt-1.5 text-xs leading-relaxed text-dim">{data.summary}</p>
      <ul className="divide-y">{data.rows.slice(0, 4).map(row => (
        <li key={row.to}>
          <Link to={row.to} className="flex items-center gap-2 px-4 py-2.5 text-xs hover:bg-hover">
            <span className="min-w-0 flex-1 break-words">
              <span className="block font-medium">{row.title}</span>
              <span className="mt-1 block text-dim">{row.detail}</span>
            </span>
            <ArrowRight size={13} className="shrink-0 text-dim" aria-hidden />
          </Link>
        </li>
      ))}</ul>
    </>}
  </section>
}

function Tools({title, icon: Icon, links}: {title: string; icon: LucideIcon; links: [string, string][]}) {
  return <section className="rounded-xl border bg-panel p-4">
    <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold"><Icon size={16} aria-hidden />{title}</h2>
    <div className="flex flex-wrap gap-2">
      {links.map(([to, name]) => <Link key={to} to={to} className="btn btn-sm">{name}</Link>)}
    </div>
  </section>
}

function Management({admin}: {admin: boolean}) {
  const settings: [string, string][] = [['/settings/providers', '模型接入'], ['/settings/notify', '通知设置'], ['/settings/system', '运行环境']]
  if (admin) settings.push(['/settings/identity', '账号与权限'], ['/settings/audit', '操作审计'])
  return <div className="grid gap-3 md:grid-cols-2">
    <Tools title="数据与指标" icon={Database} links={[
      ['/data', '接入数据'], ['/data/ontology', '业务对象与编码'], ['/modeling', '建模与对账'],
      ['/ledger/calibers', '指标管理'], ['/ledger/drafts', '口径草稿'],
    ]} />
    <Tools title="监控与分析" icon={BellRing} links={[
      ['/monitoring/watches', '管理监控'], ['/monitoring/maintenance', '批量维护监控'], ['/monitoring/plans', '归因方案'],
      ['/monitoring/reviews', '复核记录'], ['/decisions', '决策'],
    ]} />
    <Tools title="发布与运行" icon={Workflow} links={[
      ['/studio', '编排工作流'], ['/apps?tab=apps', '应用'], ['/schedules', '定时任务'],
      ['/runs', '运行记录'], ['/evals', '回归评测'], ['/tools', '工具'], ['/knowledge', '知识库'],
    ]} />
    <Tools title="系统设置" icon={Settings} links={settings} />
  </div>
}

export function WorkPage({management = false}: {management?: boolean}) {
  const me = usePrincipal()
  const [reload, setReload] = useState(0)
  const directory = canBrowseDefinitions(me)
  if (!me || (management && !atLeast(me, 'builder'))) return null
  return <div className="flex h-full min-w-0 flex-col" data-work-page={management ? 'management' : 'personal'}>
    <PageHeader icon={management ? <SlidersHorizontal size={14} /> : <Inbox size={14} />}
      title={management ? '管理' : '我的工作'} actions={
        <button className="btn btn-xs" type="button" onClick={() => setReload(n => n + 1)}>
          <RefreshCw size={12} aria-hidden />刷新
        </button>} />
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-5xl space-y-4 p-3 sm:p-5">
        {management ? <Management admin={atLeast(me, 'admin')} /> : (
          <div className="flex flex-wrap gap-2">
            {directory && <Link to="/metrics" className="btn btn-sm btn-primary">查指标口径</Link>}
            <Link to="/monitoring/watches?create=1" className="btn btn-sm">新建监控</Link>
            <Link to="/modeling" className="btn btn-sm">查看建模工作区</Link>
            <Link to="/settings/prefs" className="btn btn-sm">个人设置</Link>
          </div>
        )}
        {management && <h2 className="text-sm font-semibold">待核对事项</h2>}
        <div key={JSON.stringify([me?.username, me?.role, me?.groups, directory, reload])} className="grid gap-3 md:grid-cols-2">
          {!management && <WorkList title="我的待办" icon={Inbox} to="/apps?tab=inbox" load={inbox} />}
          {!management && <WorkList title="监控异常" icon={BellRing} to="/monitoring/incidents" load={incidents} />}
          {directory && <WorkList title="口径建议" icon={FileCheck2} to="/metrics?pending=1" load={guidance} />}
          <WorkList title="建模核对" icon={ClipboardList} to="/modeling" load={confirmations} />
          {directory && <WorkList title="指标变更申请" icon={FileCheck2} to="/metrics?requests=1" load={requests} />}
        </div>
      </div>
    </div>
  </div>
}
