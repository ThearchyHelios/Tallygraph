import { useState } from 'react'
import { Link } from 'react-router-dom'
import {
  ArrowRight, BellRing, ClipboardList, Database, FileCheck2, Inbox, RefreshCw, Settings,
  SlidersHorizontal, Workflow, type LucideIcon,
} from 'lucide-react'
import { get, qs } from '../api/http'
import { canBrowseDefinitions } from '../components/shellCommands'
import { PageHeader, Skeleton } from '../components/ui'
import { formatDateTime } from '../lib/format'
import { atLeast, usePrincipal } from '../store/auth'
import { useLoad, usePoll } from './apps/shared'

type Item = {
  title: string; to: string; action: string; detail: string; priority: boolean; due: string | null
}
type Queue = { items: Item[]; next_cursor: string | null; no_watches?: boolean }

const areas = {
  inbox: ['我的待办', Inbox, '/apps?tab=inbox', '暂时没有派给你的待办。'],
  incidents: ['监控异常', BellRing, '/monitoring/incidents', '没有待跟踪或待复核的异常。'],
  proposals: ['口径建议', FileCheck2, '/metrics?pending=1', '没有待审核的口径建议。'],
  requests: ['指标变更申请', FileCheck2, '/metrics?requests=1', '暂无待处理的申请。'],
  modeling: ['建模核对', ClipboardList, '/modeling', '暂无待确认或待核对事项。'],
  maintenance: ['监控维护', BellRing, '/monitoring/maintenance?issues=1', '没有需要处理的监控。'],
} as const
type Area = keyof typeof areas

function WorkList({area, q}: {area: Area; q: string}) {
  const [title, Icon, to, empty] = areas[area]
  const [pages, setPages] = useState([''])
  const cursor = pages[pages.length - 1]
  const {data, error, loading, reload} = useLoad(signal =>
    get<Queue>('/work/' + area + qs({q, cursor}), {signal}), [area, cursor, q])
  const next = data?.next_cursor
  const previous = pages.length > 1
  return <section className="min-w-0 rounded-xl border bg-panel" aria-label={title}>
    <div className="flex items-center gap-2 px-4 py-3">
      <Icon size={16} className="shrink-0 text-accent" aria-hidden />
      <h2 className="min-w-0 flex-1 text-sm font-semibold">{title}</h2>
      <Link to={to} className="shrink-0 text-xs text-accent hover:underline">查看全部</Link>
    </div>
    {error ? <div role="alert" className="flex flex-wrap items-center gap-2 p-4 text-xs">
      暂时无法读取，请检查权限或网络。
      <button type="button" className="btn btn-xs" disabled={loading} onClick={() => void reload()}>重试</button>
    </div> : !data ? <div className="p-4"><Skeleton rows={2} /></div> : <>
      {!data.items.length && <p className="px-4 pb-3 text-xs leading-relaxed text-dim">
        {previous ? '工作内容已变化，请返回上一页。' : q ? '没有匹配的事项。' : data.no_watches
          ? '还没有跟踪任务。可先新建监控，核对规则后再启用。' : empty}
      </p>}
      <ul className="divide-y">{data.items.map(row => {
        const overdue = row.due && Date.parse(row.due) < Date.now()
        const detail = [row.detail, row.due && (overdue ? '已逾期 ' : '截止 ') + formatDateTime(row.due)]
          .filter(Boolean).join(' · ')
        return <li key={row.to}>
          <Link to={row.to} className="flex items-center gap-2 px-4 py-2.5 text-xs hover:bg-hover">
            <span className="min-w-0 flex-1 break-words">
              <span className="block font-medium">{row.title}</span>
              {detail && <span className={'mt-1 block ' + (overdue ? 'text-st-failed' : 'text-dim')}>{detail}</span>}
            </span>
            <span className={'flex shrink-0 items-center gap-1 ' + (row.priority || overdue ? 'text-st-failed' : 'text-accent')}>
              {row.priority && '优先 · '}{row.action}<ArrowRight size={13} aria-hidden />
            </span>
          </Link>
        </li>
      })}</ul>
    </>}
    {(next || previous) && <div className="flex items-center justify-between border-t px-4 py-2 text-xs text-dim">
      <button className="btn btn-xs" type="button" onClick={() => setPages(pages.slice(0, -1))}
        disabled={loading || !previous}>上一页</button>
      第 {pages.length} 页
      <button className="btn btn-xs" type="button" onClick={() => next && setPages([...pages, next])}
        disabled={loading || !next}>下一页</button>
    </div>}
  </section>
}

function WorkBoard({management, directory}: {management: boolean; directory: boolean}) {
  const sections: Area[] = management ? ['maintenance', 'modeling'] : ['inbox', 'incidents', 'modeling']
  if (directory) sections.push('proposals', 'requests')
  const [query, setQuery] = useState('')
  const [text, setText] = useState('')
  const [scope, setScope] = useState('')
  return <>
    <form className="flex flex-wrap items-center gap-2" onSubmit={e => {e.preventDefault(); setQuery(text.trim())}}>
      <select className="field sm:max-w-40" value={scope} onChange={e => setScope(e.target.value)} aria-label="事项类别">
        <option value="">全部事项</option>
        {sections.map(key => <option key={key} value={key}>{areas[key][0]}</option>)}
      </select>
      <input className="field min-w-32 flex-1" type="search" maxLength={200} value={text} aria-label="查找工作事项"
        placeholder="输入事项名称" onChange={e => {setText(e.target.value); if (!e.target.value) setQuery('')}} />
      <button className="btn btn-sm" type="submit">查找</button>
      {(scope || text) && <button className="btn btn-sm" type="button"
        onClick={() => {setText(''); setQuery(''); setScope('')}}>清除筛选</button>}
    </form>
    <div className={'grid gap-3 ' + (!scope ? 'md:grid-cols-2' : '')}>
      {sections.filter(area => !scope || scope === area).map(area =>
        <WorkList key={area + ':' + query} area={area} q={query} />)}
    </div>
  </>
}

function Tools({title, icon: Icon, links}: {title: string; icon: LucideIcon; links: [string, string][]}) {
  return <section className="rounded-xl border bg-panel p-4">
    <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold"><Icon size={16} aria-hidden />{title}</h2>
    <div className="flex flex-wrap gap-2">
      {links.map(([to, name]) => <Link key={to} to={to} className="btn btn-sm">{name}</Link>)}
    </div>
  </section>
}

type Load = {title: string; running: number; waiting: number; limit: number; priority: number; oldest_seconds: number}
type Capacity = {
  classes: Record<string, Load>; max_total: number; interactive_reserve: number; bulk_limit: number
}

function JobCapacity() {
  const {data, error, reload, loading} = useLoad(signal => get<Capacity>('/work/capacity', {signal}), [])
  usePoll(reload, 15000, !loading && !error)
  if (error) return <div role="alert" className="flex items-center gap-2 rounded-xl border bg-panel p-4 text-xs">
    暂时无法读取任务负载。
    <button className="btn btn-xs" type="button" onClick={() => void reload()}>重试</button>
  </div>
  if (!data) return <Skeleton rows={1} />
  const rows = Object.entries(data.classes)
  const running = rows.reduce((sum, [, row]) => sum + row.running, 0)
  const waiting = rows.reduce((sum, [, row]) => sum + row.waiting, 0)
  return <details className="min-w-0 rounded-xl border bg-panel p-4 text-xs" data-capacity="">
    <summary className="cursor-pointer text-sm font-medium">
      任务负载
      <span className="mx-3 text-xs font-normal text-dim">执行中 {running} / {data.max_total}</span>
      <span className={waiting ? 'text-warn' : 'text-dim'}>排队 {waiting} 项</span>
    </summary>
    <p className="mt-2 leading-relaxed text-dim">
      每 15 秒更新。为问数保留 {data.interactive_reserve} 个名额，
      调查、建模、回放与评测合计最多使用 {data.bulk_limit} 个。
      各类共享总上限，长时间等待会提高优先级。工作流运行另行计数。
    </p>
    <ul className="my-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">{rows.map(([key, row]) =>
      <li key={key} data-workload={key} className="rounded-lg border p-3">
        <div className="flex flex-wrap justify-between gap-2">
          <span className="font-semibold">{row.title}</span>
          <span className={row.waiting ? 'text-warn' : 'text-dim'}>排队 {row.waiting} 项</span>
        </div>
        <p className="mt-1 text-dim">执行中 {row.running} / {row.limit} · 基础优先级 {row.priority}</p>
        {row.waiting > 0 && <p className="mt-1 text-warn">最长等待 {row.oldest_seconds} 秒</p>}
      </li>)}</ul>
    <Link className="btn btn-xs" to="/settings/prefs">查看并发设置</Link>
  </details>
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
        {management ? <h2 className="text-sm font-semibold">待核对事项</h2> : (
          <div className="flex flex-wrap gap-2">
            {directory && <Link to="/metrics" className="btn btn-sm btn-primary">查指标口径</Link>}
            <Link to="/monitoring/watches?create=1" className="btn btn-sm">新建监控</Link>
            <Link to="/modeling" className="btn btn-sm">查看建模工作区</Link>
            <Link to="/settings/prefs" className="btn btn-sm">个人设置</Link>
          </div>
        )}
        <WorkBoard key={JSON.stringify([me.username, me.role, me.groups, directory, management, reload])}
          management={management} directory={directory} />
        {management && <JobCapacity key={reload} />}
        {management && <Management admin={atLeast(me, 'admin')} />}
      </div>
    </div>
  </div>
}
