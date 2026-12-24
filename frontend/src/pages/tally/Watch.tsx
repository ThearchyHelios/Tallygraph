import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Bell, ChevronRight, Play } from 'lucide-react'
import { actionKey, fmt, periodText, send, short, stamp, useJob, useRemote, type Data, type Result } from './api'
import { ErrorLine, Field, Raw, Table } from './common'

const measures: Record<string, string> = {
  value: '本期原值', delta: '比较差额', rate: '组内贡献', mix: '结构贡献', entry: '成员进退',
}
const signs: Record<string, string> = { lt: '小于', le: '小于等于', gt: '大于', ge: '大于等于' }
const states: Record<string, string> = {
  active: '监控中', paused: '已暂停', blocked: '待处理', stopped: '已停止', complete: '已完成', replaced: '已交接',
  skipped: '已跳过', running: '执行中', retry: '等待重试', open: '待认领', acknowledged: '已认领', resolved: '已解决', dismissed: '已排除',
}

function selectOptions(items: Record<string, string>) {
  return Object.entries(items).map(([key, value]) => <option key={key} value={key}>{value}</option>)
}

export function RegisterWatch({ result }: { result: Result }) {
  const job = useJob(), navigate = useNavigate()
  const [measure, setMeasure] = useState('value')
  const [proposal, set] = useState<Data>()
  const [open, setOpen] = useState(false)
  const { data } = useRemote<Data>(open ? '/watches' : null)
  const q = result.request, r = result.release
  const fixed = q.as_of || q.reference && q.reference.kind !== 'actual'
  const unit = measure === 'value' ? r.unit : result.analysis!.comparison?.unit
  const eligible = Object.fromEntries(Object.entries(measures).filter(([k]) =>
    k === 'value' || (k === 'delta' ? result.analysis!.comparison : q.operations.includes('C06') && result.analysis!.views.C06)))
  return <details className="tg-panel tg-details" onToggle={e => setOpen(e.currentTarget.open)}>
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
      <p>从 {periodText(q.period)} 开始，按 {r.calendar.zone} 的 {r.calendar.cutoff} 切日。每期重新取数，沿用本次分组、筛选和实际参照的日期间隔。信号保存在工作区。</p>
      <Field label="监控名称"><input className="field" required name="name" defaultValue={r.name + ' · 窗口监控'} maxLength={180} /></Field>
      <div className="tg-dates">
        <Field label="判断依据"><select className="field" name="measure" value={measure} onChange={e => setMeasure(e.target.value)}>
          {selectOptions(eligible)}</select></Field>
        <Field label="触发条件"><select className="field" name="comparison">{selectOptions(signs)}</select></Field>
        <Field label={'阈值（' + unit + '）'}><input className="field" type="number" step="any" required name="threshold"
          placeholder={unit === '%' ? '例如 60 表示 60%' : '输入阈值'} /></Field>
        <Field label="窗口结束后等待（分钟）"><input className="field" type="number" name="late_minutes" required min={0} max={10080} defaultValue={0} /></Field>
        <Field label="每次前移（业务日）"><input className="field" type="number" name="every_days" required min={1} max={366} defaultValue={1} /></Field>
        <Field label="监控窗口数"><input className="field" type="number" name="windows" required min={1} max={fixed ? 1 : 366} defaultValue={1} /></Field>
      </div>
      {fixed && <p>批准参照或固定的知识时点仅适用于这一个窗口。</p>}
      {data?.watches.some((x: Data) => x.status === 'paused') && <Field label="交接原监控">
        <select className="field" name="replaces"><option value="">新建独立监控</option>
          {data.watches.filter((x: Data) => x.status === 'paused').map((x: Data) =>
            <option key={x.id} value={x.id}>{x.rule?.name} · {short(x.id)}</option>)}</select></Field>}
      {proposal && <div className="tg-note" role="status">
        <b>共 {proposal.estimate.windows} 期 · 预计 {proposal.estimate.total_queries} 次查询</b>
        <p>首次到期 {stamp(proposal.estimate.first_at)}，最后到期 {stamp(proposal.estimate.last_at)}。读取上限合计 {proposal.estimate.total_rows_limit.toLocaleString()} 行。</p>
        {new Date(proposal.estimate.first_at).getTime() < Date.now() && <p>首期已到期，启用后调度器可立即执行。</p>}
      </div>}
      <ErrorLine message={job.error} />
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
  return <form className="tg-tight" method="post" action={'/api/tally' + path} onSubmit={e => {
    e.preventDefault()
    const data = new FormData(e.currentTarget)
    void job.run(async () => {
      await send(path, { ...Object.fromEntries(data), revision })
      reload()
    })
  }}>
    <div className="tg-line">
      <Field label={revision ? '监控操作' : '信号处理'}><select className="field" required defaultValue="" name={revision ? 'command' : 'action'}>
        <option value="" disabled>请选择操作</option>{selectOptions(choices)}</select></Field>
      <Field label="操作依据"><input className="field" required name="reason" maxLength={180} /></Field>
      <button type="submit" disabled={job.busy} className="btn btn-ghost">确认操作</button>
    </div>
    <ErrorLine message={job.error} />
  </form>
}

function WindowState({ item }: { item: Data }) {
  const d = item.decision
  if (item.unavailable) return <>原件不可用</>
  if (item.updated) return <span className="tg-warn">原件已更新，请核对</span>
  if (item.state !== 'complete') return <>{states[item.state]} {d?.message}</>
  return <span className={d.triggered ? 'tg-warn' : 'tg-positive'}>{fmt(d.value, d.unit, false, 5)} · {d.triggered ? states[item.handling] : '未触发'}</span>
}

function Detail({ watch, reload }: { watch: Data; reload: () => void }) {
  const job = useJob()
  const x = watch, rule = x.rule, unit = x.approved?.unit
  return <div className="tg-stack">
    <section className="tg-panel tg-stack">
      <div className="tg-line"><Link className="tg-link" to="/tally/watches">全部监控</Link>
        <ChevronRight size={14} aria-hidden /><h2>{rule?.name || short(x.id)}</h2><span className="tg-pill">{states[x.status]}</span>
        {x.status === 'active' && Date.parse(x.next_at) <= Date.now() && <button className="btn btn-primary tg-actions"
          disabled={job.busy} type="button" onClick={() => void job.run(async () => { await send('/watches/' + x.id + '/run'); reload() })}>
          <Play size={13} aria-hidden />执行到期窗口</button>}
      </div>
      {rule && <><b>{measures[rule.measure]} {signs[rule.comparison]} {rule.threshold} {unit}</b>
        <p>已处理 {x.position} / {rule.windows} 期，每 {rule.every_days} 个业务日向前移动一次。
          {x.next_at && '下次到期 ' + stamp(x.next_at)}</p></>}
      {x.unavailable && <p>授权已变化，仅保留运行状态和停止操作。</p>}
      <ErrorLine message={job.error} />
      {commands[x.status] && <Operation key={x.revision} path={'/watches/' + x.id + '/control'}
        revision={x.revision} choices={x.unavailable ? { stop: '停止' } : commands[x.status]} reload={reload} />}
      {rule && <Raw title="批准配置及预算" data={{ rule, approval: x.approved, replaces: x.replaces }} />}
    </section>
    {x.windows?.map((w: Data) => <article className="tg-panel tg-stack" key={w.id}>
      <div className="tg-line"><h3>第 {w.position + 1} 期 · {periodText(w.period)}</h3>
        <WindowState item={w} /><span className="tg-meta">第 {w.attempt} 次执行</span>
        {w.record_id && <Link className="tg-actions tg-link" to={'/tally/records/' + w.record_id}>查看本期归因 <ChevronRight size={14} aria-hidden /></Link>}
      </div>
      {w.decision?.missing?.length > 0 && <p>本期另有未完成的分析，详情见原件。</p>}
      {w.decision?.action_id && <p>待核对动作 {short(w.decision.action_id)} · <Link className="tg-link" to="/tally/history">查看动作账本</Link></p>}
      {w.handling !== 'none' && !w.unavailable && <Operation key={w.handling} path={'/signals/' + w.id + '/handle'} reload={reload}
        choices={Object.fromEntries(['acknowledged', 'resolved', 'dismissed', 'open'].filter(k => k !== w.handling).map(k => [k, states[k]]))} />}
      {w.events?.filter((e: Data) => e.reason).map((e: Data) => <p key={e.at}>
        {stamp(e.at)} · {states[e.kind.replace('signal_', '')] || e.kind} · {e.reason}</p>)}
    </article>)}
  </div>
}

export function Watches({ uid, refresh, reload }: { uid?: string; refresh: number; reload: () => void }) {
  const { data, error } = useRemote<Data>(uid ? '/watches/' + uid : '/watches', refresh)
  if (!data) return error ? <ErrorLine message={error} /> : <p role="status">正在读取监控…</p>
  if (uid) return <Detail watch={data} reload={reload} />
  return <section className="tg-panel tg-stack">
    <h2>业务窗口监控</h2>
    <p>在分析结果中创建监控。每个窗口只保留一次有效判断，信号可回到当期观测、比较和贡献明细。</p>
    {!data.scheduler && <p className="tg-note">此服务已关闭自动调度，可在监控详情中手动执行到期窗口。</p>}
    {data.watches.length ? <Table title="我的监控" headers={['监控名称', '条件', '状态', '进度', '最近窗口', '下次到期']}>
      {data.watches.map((x: Data) => <tr key={x.id}>
        <th scope="row"><Link className="tg-link" to={'/tally/watches/' + x.id}>{x.rule?.name || short(x.id)}</Link></th>
        <td>{x.rule ? measures[x.rule.measure] + ' ' + signs[x.rule.comparison] + ' ' + x.rule.threshold + x.approved.unit : '无权查看'}</td>
        <td>{states[x.status]}</td><td>{x.rule && x.position + ' / ' + x.rule.windows}</td>
        <td>{x.windows?.length ? <WindowState item={x.windows[0]} /> : '—'}</td><td>{x.next_at ? stamp(x.next_at) : '—'}</td>
      </tr>)}
    </Table> : <Link className="tg-link" to="/tally/history">从历史分析创建监控</Link>}
  </section>
}
