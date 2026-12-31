import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Activity, Bell, ChevronRight, Clock3, ListChecks, PauseCircle, Play, Radio, SearchX, TriangleAlert } from 'lucide-react'
import { actionKey, fmt, periodText, send, short, stamp, useJob, useRemote, type Data, type Result } from './api'
import { ErrorLine, Field, Raw, Table } from './common'
import { EmptyState, FilterBar, KpiCard, KpiStrip, SectionCard, StatusPill, type PillTone } from './ui/primitives'

const measures: Record<string, string> = {
  value: '本期原值', delta: '比较差额', rate: '组内贡献', mix: '结构贡献', entry: '成员进退',
}
const signs: Record<string, string> = { lt: '小于', le: '小于等于', gt: '大于', ge: '大于等于' }
const states: Record<string, string> = {
  active: '监控中', paused: '已暂停', blocked: '待处理', stopped: '已停止', complete: '已完成', replaced: '已交接',
  skipped: '已跳过', running: '执行中', retry: '等待重试', open: '待认领', acknowledged: '已认领', resolved: '已解决', dismissed: '已排除',
}

const tones: Record<string, PillTone> = {
  active: 'good', complete: 'good', paused: 'caution', blocked: 'danger', running: 'accent', retry: 'caution',
  open: 'caution', acknowledged: 'accent', resolved: 'good',
}
const filters = [
  { id: 'all', label: '全部' },
  ...['active', 'paused', 'blocked', 'complete', 'stopped', 'replaced'].map(id => ({ id, label: states[id] })),
]

function WatchStatus({ status }: { status: string }) {
  return <StatusPill tone={tones[status]}>{states[status] ?? status}</StatusPill>
}

function Threshold({ watch }: { watch: Data }) {
  const { rule, approved } = watch
  return rule ? <StatusPill tone="accent">
    {measures[rule.measure]} {signs[rule.comparison]} {rule.threshold} {approved?.unit}
  </StatusPill> : <StatusPill>无权查看</StatusPill>
}

function selectOptions(items: Record<string, string>) {
  return Object.entries(items).map(([key, value]) => <option key={key} value={key}>{value}</option>)
}

export function RegisterWatch({ result }: { result: Result }) {
  const job = useJob(), navigate = useNavigate()
  const [measure, setMeasure] = useState('value')
  const [proposal, set] = useState<Data>()
  const [open, setOpen] = useState(false)
  const { data, error } = useRemote<Data>(open ? '/watches' : null)
  const q = result.request, r = result.release
  const fixed = q.as_of || q.reference && q.reference.kind !== 'actual'
  const unit = measure === 'value' ? r.unit : result.analysis!.comparison?.unit
  const eligible = Object.fromEntries(Object.entries(measures).filter(([k]) =>
    k === 'value' || (k === 'delta' ? result.analysis!.comparison : q.operations.includes('C06') && result.analysis!.views.C06)))
  return <details className="tg-panel tg-details tg-ops-disclosure" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary><Bell size={15} aria-hidden /> 按本次口径创建监控</summary>
    <form className="tg-stack" action="/api/tally/watches" method="post" onChange={() => { set(undefined); job.clear() }}
      onSubmit={e => {
        e.preventDefault()
        const inputs = Object.fromEntries(new FormData(e.currentTarget))
        void job.run(async () => {
          if (proposal) {
            const watch = await send<Data>('/watches', { rule: proposal.rule, key: proposal.key,
              approval_id: proposal.approval_id, replaces: proposal.replaces })
            navigate('/tally/watches/' + watch.id)
          } else {
            const { replaces, ...config } = inputs
            const rule = { ...config, request: q }
            const approved = await send<Data>('/watches/preview', rule)
            set({ rule, approval_id: approved.approval_id, key: actionKey(), replaces: replaces || null,
              estimate: approved })
          }
        })
      }}>
      <fieldset className="tg-stack" disabled={job.busy} aria-label="监控条件与窗口">
        <div className="tg-line">
          <StatusPill tone="accent">{periodText(q.period)}</StatusPill>
          <span>{r.calendar.zone} · {r.calendar.cutoff} 切日</span>
        </div>
        <p>从本期开始，每期重新取数，沿用本次分组、筛选和实际参照的日期间隔。信号保存在工作区。</p>
        <Field label="监控名称"><input className="field" required name="name" defaultValue={r.name + ' · 窗口监控'} maxLength={180} /></Field>
        <div className="tg-ops-fields">
          <Field label="判断依据"><select className="field" name="measure" value={measure} onChange={e => setMeasure(e.target.value)}>
            {selectOptions(eligible)}</select></Field>
          <Field label="触发条件"><select className="field" name="comparison">{selectOptions(signs)}</select></Field>
          <Field label={'阈值（' + unit + '）'}><input className="field" type="number" step="any" required name="threshold"
            placeholder={unit === '%' ? '例如 60 表示 60%' : '输入阈值'} /></Field>
        </div>
        <div className="tg-ops-fields">
          <Field label="窗口结束后等待（分钟）"><input className="field" type="number" name="late_minutes" required min={0} max={10080} defaultValue={0} /></Field>
          <Field label="每次前移（业务日）"><input className="field" type="number" name="every_days" required min={1} max={366} defaultValue={1} /></Field>
          <Field label="监控窗口数"><input className="field" type="number" name="windows" required min={1} max={fixed ? 1 : 366} defaultValue={1} /></Field>
        </div>
        {fixed && <p className="tg-ops-notice" data-tone="caution">批准参照或固定的知识时点仅适用于这一个窗口。</p>}
        {data?.watches.some((x: Data) => x.status === 'paused') && <Field label="交接原监控">
          <select className="field" name="replaces"><option value="">新建独立监控</option>
            {data.watches.filter((x: Data) => x.status === 'paused').map((x: Data) =>
              <option key={x.id} value={x.id}>{x.rule?.name} · {short(x.id)}</option>)}</select></Field>}
      </fieldset>
      {proposal && <div className="tg-ops-notice" role="status">
        <b>共 {proposal.estimate.windows} 期 · 预计 {proposal.estimate.total_queries} 次查询</b>
        <p>首次到期 {stamp(proposal.estimate.first_at)}，最后到期 {stamp(proposal.estimate.last_at)}。读取上限合计 {proposal.estimate.total_rows_limit.toLocaleString()} 行。</p>
        {new Date(proposal.estimate.first_at).getTime() < Date.now() && <p>首期已到期，启用后调度器可立即执行。</p>}
      </div>}
      <ErrorLine message={job.error || error} />
      <div><button type="submit" disabled={job.busy} className="btn btn-primary">{proposal ? '确认并启用监控' : '预览监控计划'}</button></div>
    </form>
  </details>
}

const commands: Record<string, Record<string, string>> = {
  active: { pause: '暂停', stop: '停止' }, paused: { resume: '恢复', stop: '停止' },
  blocked: { retry: '重新预留并重试', skip: '跳过本窗口', stop: '停止' },
}
function Operation({ path, choices, reload, revision }: {
  path: string; choices: Record<string, string>; reload: () => void; revision?: number
}) {
  const job = useJob()
  const isWatch = revision != null
  return <form className="tg-stack" aria-label={isWatch ? '监控操作' : '处理本期信号'} method="post" action={'/api/tally' + path} onSubmit={e => {
    e.preventDefault()
    const data = new FormData(e.currentTarget)
    void job.run(async () => {
      await send(path, { ...Object.fromEntries(data), revision })
      reload()
    })
  }}>
    <div className="tg-action-bar tg-ops-controls">
      <Field label={isWatch ? '监控操作' : '信号处理'}><select className="field" required defaultValue="" name={isWatch ? 'command' : 'action'}>
        <option value="" disabled>请选择操作</option>{selectOptions(choices)}</select></Field>
      <Field label="操作依据"><input className="field" required name="reason" maxLength={180} /></Field>
      <button type="submit" disabled={job.busy} className="btn">确认操作</button>
    </div>
    <ErrorLine message={job.error} />
  </form>
}

function WindowState({ item }: { item: Data }) {
  const d = item.decision
  if (item.unavailable) return <StatusPill>原件不可用</StatusPill>
  if (item.updated) return <StatusPill tone="caution">原件已更新，请核对</StatusPill>
  if (item.state !== 'complete') return <><WatchStatus status={item.state} />{d?.message && <small>{d.message}</small>}</>
  return <span className="tg-line">
    <strong>{fmt(d.value, d.unit, false, 5)}</strong>
    {d.triggered ? <WatchStatus status={item.handling} /> : <StatusPill tone="good">未触发</StatusPill>}
  </span>
}

function WindowCard({ item, reload }: { item: Data; reload: () => void }) {
  const events: Data[] = item.events?.filter((e: Data) => e.reason) ?? []
  return <article className="tg-ops-item">
    <div className="tg-line">
      <StatusPill>第 {item.position + 1} 期</StatusPill>
      <h3>{periodText(item.period)}</h3>
      <WindowState item={item} /><span className="tg-meta">第 {item.attempt} 次执行</span>
      {item.record_id && <Link className="tg-actions tg-link" to={'/tally/records/' + item.record_id}>
        查看本期归因 <ChevronRight size={14} aria-hidden /></Link>}
    </div>
    {item.decision?.missing?.length > 0 && <p>本期另有未完成的分析，详情见原件。</p>}
    {item.decision?.action_id && <p className="tg-ops-notice" data-tone="caution">
      待核对动作 {short(item.decision.action_id)} · <Link className="tg-link" to="/tally/history">查看动作账本</Link></p>}
    {item.handling && item.handling !== 'none' && !item.unavailable &&
      <Operation key={item.handling} path={'/signals/' + item.id + '/handle'} reload={reload}
        choices={Object.fromEntries(['acknowledged', 'resolved', 'dismissed', 'open']
          .filter(k => k !== item.handling).map(k => [k, states[k]]))} />}
    {events.length > 0 && <ul className="tg-ops-events">{events.map(e => <li key={e.at}>
      <time dateTime={e.at}>{stamp(e.at)}</time>
      <b>{states[e.kind.replace('signal_', '')] || e.kind}</b>{e.reason}
    </li>)}</ul>}
  </article>
}

function Detail({ watch, reload }: { watch: Data; reload: () => void }) {
  const job = useJob()
  const { rule, status, windows, unavailable } = watch
  const due = !unavailable && status === 'active' && Date.parse(watch.next_at) <= Date.now()
  return <div className="tg-stack">
    <div className="tg-line">
      <Link className="tg-link" to="/tally/watches">全部监控</Link>
      <ChevronRight size={14} aria-hidden /><span className="tg-meta">{short(watch.id)}</span>
    </div>
    <SectionCard className="tg-ops" title={rule?.name || short(watch.id)} icon={<Bell size={18} aria-hidden />}
      badge={<WatchStatus status={status} />}
      actions={due && <button className="btn btn-primary" disabled={job.busy} type="button"
        onClick={() => void job.run(async () => { await send('/watches/' + watch.id + '/run'); reload() })}>
        <Play size={13} aria-hidden />执行到期窗口</button>}>
      {rule && <>
        <div className="tg-line">
          <Threshold watch={watch} />
          <span>每 {rule.every_days} 个业务日向前移动一次</span>
          {watch.next_at && <span className="tg-actions"><Clock3 size={14} aria-hidden /> 下次到期 {stamp(watch.next_at)}</span>}
        </div>
        <label className="tg-watch-progress">已处理 {watch.position} / {rule.windows} 期
          <progress max={rule.windows} value={watch.position} /></label>
      </>}
      {unavailable && <p className="tg-ops-notice" data-tone="caution">授权已变化，仅保留运行状态和停止操作。</p>}
      <ErrorLine message={job.error} />
      {commands[status] && <Operation key={watch.revision} path={'/watches/' + watch.id + '/control'}
        revision={watch.revision} choices={unavailable ? { stop: '停止' } : commands[status]} reload={reload} />}
      {rule && <Raw title="批准配置及预算" data={{ rule, approval: watch.approved, replaces: watch.replaces }} />}
    </SectionCard>
    {windows && <SectionCard className="tg-ops" title="窗口记录" icon={<ListChecks size={18} aria-hidden />}>
      {windows.length ? <ol className="tg-ops-track">{windows.map((item: Data) => <li key={item.id}>
        <WindowCard item={item} reload={reload} />
      </li>)}</ol> : <EmptyState icon={<Clock3 size={20} />} title="暂无窗口记录" />}
    </SectionCard>}
  </div>
}

export function Watches({ uid, refresh, reload }: { uid?: string; refresh: number; reload: () => void }) {
  const { data, error } = useRemote<Data>(uid ? '/watches/' + uid : '/watches', refresh)
  const [query, search] = useState('')
  const [status, select] = useState('all')
  if (!data) return error ? <ErrorLine message={error} /> : <p role="status">正在读取监控…</p>
  if (uid) return <Detail watch={data} reload={reload} />
  const watches: Data[] = data.watches
  const term = query.trim().toLowerCase()
  const rows = watches.filter(x => (status === 'all' || x.status === status)
    && (x.rule?.name || x.id).toLowerCase().includes(term))
  // The list endpoint returns the latest window only. Older signals are available in the detail timeline.
  const pending = watches.filter(x => ['open', 'acknowledged'].includes(x.windows?.[0]?.handling)).length
  return <SectionCard className="tg-ops" title="业务窗口监控" icon={<Bell size={18} aria-hidden />}
    subtitle="在分析结果中创建监控。每个窗口只保留一次有效判断，信号可回到当期观测、比较和贡献明细。">
    <KpiStrip label="业务窗口监控概览">
      <KpiCard label="监控总数" value={watches.length} icon={<Radio size={15} aria-hidden />} />
      <KpiCard label="监控中" value={watches.filter(x => x.status === 'active').length} tone="positive"
        icon={<Activity size={15} aria-hidden />} />
      <KpiCard label="已暂停" value={watches.filter(x => x.status === 'paused').length} icon={<PauseCircle size={15} aria-hidden />} />
      <KpiCard label="待处理信号" value={pending} tone={pending ? 'warn' : 'neutral'} meta="最近窗口 · 待认领或已认领"
        icon={<TriangleAlert size={15} aria-hidden />} />
    </KpiStrip>
    {!data.scheduler && <p className="tg-ops-notice" data-tone="caution">此服务已关闭自动调度，可在监控详情中手动执行到期窗口。</p>}
    <FilterBar query={query} onQuery={search} placeholder="搜索监控名称" options={filters}
      active={status} onSelect={select} countText={rows.length + ' / ' + watches.length + ' 项'} />
    {rows.length ? <Table title="我的监控" headers={['监控名称', '条件', '状态', '进度', '最近窗口', '下次到期']}>
      {rows.map(x => <tr key={x.id}>
        <th scope="row"><Link className="tg-link" to={'/tally/watches/' + x.id}>{x.rule?.name || short(x.id)}</Link></th>
        <td><Threshold watch={x} /></td><td><WatchStatus status={x.status} /></td>
        <td>{x.rule ? x.position + ' / ' + x.rule.windows : '—'}</td>
        <td>{x.windows?.length ? <WindowState item={x.windows[0]} /> : '—'}</td>
        <td>{x.next_at ? stamp(x.next_at) : '—'}</td>
      </tr>)}
    </Table> : watches.length ? <EmptyState icon={<SearchX size={20} />} title="没有匹配的监控"
      action={<button type="button" className="btn btn-xs" onClick={() => { search(''); select('all') }}>清除筛选</button>} />
      : <EmptyState icon={<Bell size={20} />} title="暂无业务窗口监控"
        action={<Link className="tg-link" to="/tally/history">从历史分析创建监控</Link>} />}
  </SectionCard>
}
