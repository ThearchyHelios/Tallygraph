import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Download, FileCheck2, Files, Inbox as InboxIcon, ListChecks, SearchX, Undo2 } from 'lucide-react'
import {
  actionKey, assessments, change, fmt, kinds, metric, operations, periodText, send, short, stamp,
  tiers, useJob, useRemote, type Data, type Result,
} from './api'
import { ErrorLine, Field, Raw, Table } from './common'
import { Breakdown } from './Views'
import type { Done } from './Inquiry'
import { EmptyState, FilterBar, KpiCard, KpiStrip, SectionCard, StatusPill } from './ui/primitives'

export function Issue({ result, onDone }: { result: Result; onDone: Done }) {
  const job = useJob()
  const [open, setOpen] = useState(false)
  const [points, choose] = useState([result.id])
  const [key, setKey] = useState(actionKey)
  const { data, error } = useRemote<{ records: Data[] }>(open ? '/records?release_id=' + result.release.release_id : null)
  const others = data?.records.filter(x => x.id !== result.id && x.owned && !x.updated &&
    ['analysis', 'investigation', 'version'].includes(x.kind)) ?? []
  return <details className="tg-panel tg-details tg-ops-disclosure" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary><FileCheck2 size={15} aria-hidden /> 固定结果并出具报告</summary>
    <div className="tg-stack">
      <div className="tg-line">
        <StatusPill tone="accent">1 · 本次{kinds[result.kind]}</StatusPill>
        <strong>{result.release.name}</strong><code className="tg-meta">{short(result.id)}</code>
      </div>
      <p>可按勾选顺序附上同一发布的其他结果。签发时复核原件、声明和必需项，缺少必需结论时暂停分发。</p>
      <ErrorLine message={error || job.error} />
      {others.length > 0 && <div className="tg-options tg-ops-options">
        {others.map(x => <label className="tg-line" key={x.id}><input type="checkbox" checked={points.includes(x.id)}
          onChange={e => { choose(e.target.checked ? [...points, x.id] : points.filter(k => k !== x.id)); setKey(actionKey()) }} />
          {points.includes(x.id) && <StatusPill tone="accent">{points.indexOf(x.id) + 1}</StatusPill>}
          {kinds[x.kind]} · {periodText(x.period)} {x.comparison && change(x.comparison.value, x.comparison.unit)}
          <small>{stamp(x.created_at)} · {short(x.id)}</small></label>)}
      </div>}
      <div className="tg-action-bar tg-ops-footer">
        <span className={points.length > 50 ? 'tg-warn' : 'tg-meta'}>已选 {points.length} / 50 项</span>
        <button className="btn btn-primary" type="button" disabled={job.busy || points.length > 50}
          onClick={() => void job.run(async () => onDone(await send<Result>('/reports', { key, points })))}>
          核验并签发 {points.length} 项
        </button>
      </div>
    </div>
  </details>
}

function Panel({ row, result, index }: { row: Data; result: Result; index: number }) {
  const r = result.release, c = row.comparison
  const payload = row.claims[0]?.payload
  return <article className="tg-panel tg-stack tg-ops">
    <div className="tg-line tg-ops-heading">
      <StatusPill tone="accent">第 {index + 1} 项</StatusPill>
      <h3>{kinds[row.kind]} · {row.window ? periodText(row.window) : stamp(row.at)}</h3>
      <StatusPill tone={row.tier === 'formal' ? 'good' : 'caution'}>{tiers[row.tier]}</StatusPill>
      {result.owned && <Link to={'/tally/records/' + row.record_id} className="tg-link tg-actions">原件 {short(row.record_id)}</Link>}
    </div>
    {row.kind === 'analysis' && <>
      <KpiStrip label="分析摘要">
        <KpiCard label="本期" value={metric(row.value, r)} tone="accent" />
        {c && <>
          <KpiCard label={row.reference.label || periodText(row.reference)} value={metric(c.base, r)} />
          <KpiCard label={c.label} value={change(c.value, c.unit)} />
        </>}
      </KpiStrip>
      {row.filters.length > 0 && <p>{row.filters.map((f: Data) => r.dimensions[f.dimension].label +
        (f.op === 'in' ? ' 选择 ' : ' 排除 ') + f.members.join('、')).join(' · ')}</p>}
      {row.checks.filter((x: Data) => x.state !== 'satisfied').map((x: Data) =>
        <p className="tg-note" key={x.operation}>{operations[x.operation]} · {x.message}</p>)}
      {Object.entries<Data>(row.views).map(([op, view]) => op === 'C08' ?
        <details key={op} className="tg-details tg-path">
          <summary>多维排查 · {view.complete ? '搜索完成' : '仅限已搜索范围'}</summary>
          <p>各群体可能相交，不能相加。排名只能作为调查线索。</p>
          <Table title="联合群体贡献" headers={['群体', '排位', '对全体净贡献', '组内变化']}>
            {view.candidates.map((x: Data) => <tr key={x.id}><th scope="row">{x.labels.join(' · ')}</th>
              <td>{x.rank}</td><td>{change(x.global, view.unit)}</td><td>{change(x.local.delta, view.unit)}</td></tr>)}
          </Table>
        </details> : <details key={op} open={op !== 'C07'} className="tg-details tg-path">
          <summary>{operations[op]}</summary><Breakdown view={view} r={r} />
        </details>)}
      {row.cells.length > 0 && <Raw title={'按 ' + row.groups.map((k: string) => r.dimensions[k]?.label).join(' × ') + ' 分组的原值'} data={row.cells} />}
    </>}
    {row.kind === 'investigation' && payload && <>
      <div className="tg-line"><strong>{payload.proposition}</strong>
        <StatusPill>{assessments[payload.assessment]}</StatusPill></div>
      <p>{payload.subject} · {stamp(payload.start)} 至 {stamp(payload.end)}，截至 {stamp(payload.known_at)}</p>
      <KpiStrip label="调查摘要">
        <KpiCard label="支持记录" value={payload.support} />
        <KpiCard label="反证记录" value={payload.contradict} />
        {payload.minutes != null && <KpiCard label="合并重叠后" value={fmt(payload.minutes, ' 分钟')} />}
      </KpiStrip>
      {payload.response_minutes != null && <p>其中 {fmt(payload.response_minutes)} 分钟有同期替代记录。未确认实际完成量。</p>}
      {payload.gaps?.map((note: string) => <p key={note}>{note}</p>)}
      <p>替代解释 · {payload.alternative}</p><p>{payload.limit}</p>
    </>}
    {row.kind === 'version' && payload && <KpiStrip label="跨版对照摘要">
      {payload.mode === 'restate' ? <KpiCard label="重述变化" value={change(payload.restated, payload.unit)} /> : <>
        <KpiCard label="原报变化" value={change(payload.delta, payload.unit)} />
        <KpiCard label="输入变化" value={change(payload.inputs, payload.unit)} />
        <KpiCard label="规则影响" value={change(payload.rules, payload.unit)} />
      </>}
    </KpiStrip>}
    {Array.from(new Set<string>(row.claims.map((x: Data) => x.limit).filter(Boolean))).map(limit => <p key={limit}>{limit}</p>)}
    <Raw title="固定声明与原件引用" data={{
      claims: row.claims.map((x: Data) => ({ id: x.id, kind: x.kind, method: x.method, status: x.status, limit: x.limit })),
      original: row.record_id,
      basis: row.basis,
      method: row.method,
    }} />
  </article>
}

function download(value: Data) {
  const file = new Blob([JSON.stringify(value, null, 2)], { type: 'application/json' })
  const link = document.createElement('a')
  link.href = URL.createObjectURL(file)
  link.download = 'TallyGraph-' + value.delivery.record_id + '.json'
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(link.href), 10000)
}

export function Report({ result, enabled }: { result: Result; enabled: boolean }) {
  const job = useJob()
  const [name, setName] = useState(''), [receipt, done] = useState<Data>()
  const report = result.report!
  const submit = (channel: 'export' | 'inbox') => job.run(async () => {
    done(undefined)
    const response = await send<Data>('/reports/' + result.id + '/deliver', { channel, username: channel === 'inbox' && name.trim() || null })
    if (channel === 'export') download(response)
    done(response.delivery)
  })
  return <>
    <SectionCard className="tg-ops" title="固定报告" icon={<FileCheck2 size={18} aria-hidden />}
      actions={<Link className="tg-link" to="/tally/inbox"><InboxIcon size={15} aria-hidden />交付记录</Link>}>
      <KpiStrip label="固定报告摘要">
        <KpiCard label="原件数" value={report.points.length} icon={<Files size={15} aria-hidden />} />
        <KpiCard label="声明数" value={report.claims.length} icon={<ListChecks size={15} aria-hidden />} />
        {result.tier && <KpiCard label="签发状态" value={tiers[result.tier]}
          tone={result.tier === 'formal' ? 'positive' : 'warn'} />}
      </KpiStrip>
      {result.tier === 'withheld' ? <p className="tg-ops-notice" data-tone="caution">暂停出具，以下内容仅供查阅原版和核对缺口。</p> :
        result.owned && enabled && <>
          <p>只读交付至工作区。接收人须获得全部原件的读取授权。导出的离线文件无法自动收回。</p>
          <form className="tg-action-bar tg-ops-controls" aria-label="报告交付" method="post" action={'/api/tally/reports/' + result.id + '/deliver'}
            onSubmit={e => { e.preventDefault(); void submit('inbox') }}>
            <Field label="接收人账号"><input className="field" name="username" value={name} maxLength={100} disabled={job.busy}
              placeholder="留空存入本人收件箱" onChange={e => { setName(e.target.value); done(undefined) }} /></Field>
            <button className="btn btn-primary" type="submit" disabled={job.busy}><InboxIcon size={15} aria-hidden />
              {name.trim() ? '交付至工作区' : '存入收件箱'}</button>
            <button className="btn btn-ghost" type="button" disabled={job.busy} onClick={() => void submit('export')}>
              <Download size={15} aria-hidden /> 导出报告 JSON</button>
          </form>
          {receipt && <p className="tg-ops-notice" data-tone="good" role="status">已登记{receipt.channel === 'export' ? '导出' : '交付'} · {receipt.recipient} · 回执 {short(receipt.id)}</p>}
          <ErrorLine message={job.error} />
        </>}
    </SectionCard>
    {report.panels.map((x: Data, i: number) => <Panel key={x.record_id} row={x} index={i} result={result} />)}
  </>
}

export function Correction({ result, refresh }: { result: Result; refresh: () => void }) {
  const job = useJob()
  const [open, setOpen] = useState(false), [replacement, setReplacement] = useState('')
  const { data, error } = useRemote<{ records: Data[] }>(open ? '/records?kind=' + result.kind : null)
  return <details className="tg-panel tg-details tg-ops-disclosure" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary><Undo2 size={15} aria-hidden /> 更正或撤回</summary>
    <form className="tg-stack" method="post" action={'/api/tally/records/' + result.id + '/correct'}
      onSubmit={e => {
        e.preventDefault()
        const form = new FormData(e.currentTarget)
        void job.run(async () => {
          await send('/records/' + result.id + '/correct', { replacement: replacement || null,
            reason: form.get('reason'), operation: form.get('operation') || null })
          refresh()
        })
      }}>
      <p className="tg-ops-notice" data-tone="caution">保留原件和交付记录，标记受影响的声明与报告。更正需要同一业务范围内的新原件。</p>
      <div className="tg-dates">
        {result.analysis && <Field label="范围"><select name="operation" className="field"><option value="">整份原件</option>
          {result.analysis.claims.map(x => <option key={x.id} value={x.kind}>{operations[x.kind]}及其依赖项</option>)}</select></Field>}
        <Field label="替代原件"><select className="field" name="replacement" value={replacement}
          onChange={e => setReplacement(e.target.value)}><option value="">仅撤回，不替换</option>
          {data?.records.filter(x => !x.updated && x.owned && x.created_at > result.created_at && x.name === result.release.name)
            .map(x => <option key={x.id} value={x.id}>{periodText(x.period)} · v{x.version} · {short(x.id)} · {stamp(x.created_at)}</option>)}
        </select></Field>
      </div>
      <Field label="核对原因"><input required maxLength={180} name="reason" className="field" /></Field>
      <ErrorLine message={job.error || error} />
      <div className="tg-action-bar tg-ops-footer">
        <label className="tg-pick"><input type="checkbox" name="confirm" required />确认停止受影响内容的后续分发</label>
        <button type="submit" disabled={job.busy} className={replacement ? 'btn' : 'btn btn-danger'}>
          {replacement ? '登记更正' : '确认撤回'}</button>
      </div>
    </form>
  </details>
}

const channels = [
  { id: 'all', label: '全部' }, { id: 'inbox', label: '工作区交付' }, { id: 'export', label: '离线导出' },
]

export function Inbox({ refresh, reload }: { refresh: number; reload: () => void }) {
  const { data, error } = useRemote<{ deliveries: Data[] }>('/deliveries', refresh)
  const job = useJob()
  const [query, search] = useState('')
  const [channel, select] = useState('all')
  const items = data?.deliveries ?? []
  const term = query.trim().toLowerCase()
  const rows = items.filter(x => {
    if (x.unavailable) return !term && channel === 'all'
    return (channel === 'all' || x.channel === channel)
      && (!term || [x.recipient, x.record_id, x.id].some(value => value?.toLowerCase().includes(term)))
  })
  return <SectionCard className="tg-ops" title="报告交付记录" icon={<InboxIcon size={18} aria-hidden />}
    subtitle="接收、交付及导出按原版本登记。原件失效后，记录保留状态。">
    <ErrorLine message={error || job.error} />
    {!data && !error && <p role="status">正在读取交付记录…</p>}
    {data && <FilterBar query={query} onQuery={search} placeholder="搜索接收人、记录 ID 或回执"
      options={channels} active={channel} onSelect={select} countText={rows.length + ' / ' + items.length + ' 条'} />}
    {data && (rows.length ? <Table title="报告交付记录" headers={['报告', '渠道', '签发人', '接收人', '交付时间', '当前状态']}>
      {rows.map(x => <tr key={x.id}>
        {x.unavailable ? <th scope="row" colSpan={6}><StatusPill>不可用</StatusPill> · {stamp(x.created_at)}</th> : <>
          <th scope="row"><Link className="tg-link" to={'/tally/records/' + x.record_id}>{short(x.record_id)}</Link>
            <small>回执 {short(x.id)}{x.replaces && ' · 更正 ' + short(x.replaces)}</small></th>
          <td><StatusPill icon={x.channel === 'export' ? <Download size={13} aria-hidden /> : <InboxIcon size={13} aria-hidden />}>
            {x.channel === 'export' ? '离线导出' : x.outgoing ? '工作区交付' : '收到'}
          </StatusPill></td>
          <td>{x.issuer}</td><td>{x.recipient}</td><td>{stamp(x.created_at)}</td>
          <td><StatusPill tone={x.updates ? 'caution' : 'good'}>{x.updates ? '更正或撤回' : '可读'}</StatusPill>
            {x.replacement && !items.some(y => y.replaces === x.id) &&
              <button className="btn btn-xs btn-ghost" disabled={job.busy} onClick={() => void job.run(async () => {
                const next = await send<Data>('/reports/' + x.replacement + '/deliver', {
                  username: x.channel === 'inbox' && x.recipient !== '本地工作区' ? x.recipient : null,
                  replaces: x.id, channel: x.channel,
                })
                if (x.channel === 'export') download(next)
                reload()
              })}>{x.channel === 'export' ? '导出更正版' : '交付更正版'}</button>}
          </td>
        </>}
      </tr>)}
    </Table> : items.length ? <EmptyState icon={<SearchX size={20} />} title="没有匹配的交付记录"
      action={<button type="button" className="btn btn-xs" onClick={() => { search(''); select('all') }}>清除筛选</button>} />
      : <EmptyState icon={<InboxIcon size={20} />} title="暂无交付" description="打开一份分析，选择「固定结果并出具报告」。"
        action={<Link className="tg-link" to="/tally/history">查看历史结果</Link>} />)}
  </SectionCard>
}
