import { useState } from 'react'
import type { Data } from './api'
import { Field, Raw, Table } from './common'
import {
  memberKeys, pastedMembers, rosterError, selectionRequest,
  type Member, type Option, type Registration, type Signature,
} from './LearnSelection'

const status = { open: '待登记', confirmed: '已登记', withdrawn: '已撤回', deferred: '已暂缓' }
const kinds: Record<string, string> = {
  propose: '候选提议', register: '签认登记', withdraw: '撤回登记', restore: '恢复登记', defer: '暂缓', trial: '试算',
}
type Submit = (body: Data) => void

function Roster({ fields, members, change }: {
  fields: string[]; members: Member[]; change: (next: Member[]) => void
}) {
  const [error, warn] = useState('')
  const [page, go] = useState(0)
  const size = 50
  const last = Math.max(0, Math.ceil(members.length / size) - 1)
  const current = Math.min(page, last)
  const start = current * size
  const update = (next: Member[]) => { warn(''); change(next) }
  const replace = (i: number, row: Member) => update(members.map((m, j) => i === j ? row : m))
  return <fieldset className="tg-stack" onPaste={event => {
    const text = event.clipboardData.getData('text/plain')
    if (!text.includes('\t') && !text.includes('\n')) return
    event.preventDefault()
    const rows = pastedMembers(text, fields.length)
    if (!rows) {
      change(members)
      warn('未追加任何行。请按表头顺序粘贴，每行包括 YYYY-MM-DD 业务日和所有业务键，用制表符分隔。')
      return
    }
    const blank = members.length === 1 && !members[0][0] && !members[0][1].some(Boolean)
    if (!blank) go(Math.floor(members.length / size))
    update(blank ? rows : members.concat(rows))
  }}>
    <legend>独立应报清单 · {members.length} 行</legend>
    <p>按业务日逐日登记，每天的业务键不可重复。也可在输入框粘贴无表头的表格，按下列顺序追加整行。业务键保留前导零和空格。</p>
    {error && <p className="tg-warn" role="alert">{error}</p>}
    <Table title="独立应报对象及业务日" headers={['业务日', ...fields, '操作']}>
      {members.slice(start, start + size).map(([day, keys], offset) => {
        const i = start + offset
        return <tr key={i}>
          <th scope="row"><input type="date" className="field" aria-label={'第 ' + (i + 1) + ' 行业务日'}
            value={day} onChange={e => replace(i, [e.target.value, keys])} /></th>
          {fields.map((field, j) => <td key={field}><input className="field" aria-label={'第 ' + (i + 1) + ' 行 ' + field}
            value={keys[j]} onChange={e => replace(i, [day, keys.map((k, n) => n === j ? e.target.value : k)])} /></td>)}
          <td><button type="button" className="tg-link" aria-label={'移除第 ' + (i + 1) + ' 行'}
            onClick={() => update(members.filter((_, j) => j !== i))}>移除</button></td>
        </tr>
      })}
    </Table>
    <div className="tg-line">
      <button type="button" className="btn" onClick={() => {
        go(Math.floor(members.length / size))
        update([...members, ['', fields.map(() => '')]])
      }}>添加应报对象</button>
      {last > 0 && <>
        <button type="button" className="btn" disabled={!current} onClick={() => go(current - 1)}>上一页</button>
        <span>第 {current + 1} / {last + 1} 页</span>
        <button type="button" className="btn" disabled={current === last} onClick={() => go(current + 1)}>下一页</button>
      </>}
    </div>
  </fieldset>
}

function Sign({ item, option, submit }: { item: Data; option: Option; submit: Submit }) {
  const fields = memberKeys(option)
  const [draft, set] = useState<Signature>(() => ({
    option_id: option.id, item_ids: [], period: { start: '', end: '' },
    members: [['', fields.map(() => '')]], independent: false, complete: false,
  }))
  const change = (patch: Partial<Signature>) => set({ ...draft, ...patch, independent: false, complete: false })
  const { item_ids, period, members } = draft
  const signed = new Set(item_ids)
  const error = rosterError(period, members, fields.length)
  const request = selectionRequest(item, 'register', draft)
  if (!fields.length || !option.items.length) return <p className="tg-warn">缺少应报业务键或签认项目，请核对候选结构。</p>
  return <fieldset className="tg-stack">
    <legend>逐项签认 · {item_ids.length} / {option.items.length}</legend>
    {option.items.map(i => <label className="tg-pick" key={i.id}>
      <input type="checkbox" checked={signed.has(i.id)} onChange={e => change({
        item_ids: e.target.checked ? [...item_ids, i.id] : item_ids.filter(k => k !== i.id),
      })} />
      <span><b>{i.label}</b>　<code style={{ whiteSpace: 'pre-wrap' }}>{JSON.stringify(i.value)}</code>
        <br /><small>项目 <code>{i.id}</code></small></span>
    </label>)}
    <div className="tg-dates">
      <Field label="登记起日（含）"><input className="field" type="date" value={period.start}
        onChange={e => change({ period: { ...period, start: e.target.value } })} /></Field>
      <Field label="登记截止日（不含）"><input className="field" type="date" value={period.end}
        onChange={e => change({ period: { ...period, end: e.target.value } })} /></Field>
    </div>
    <Roster fields={fields} members={members} change={next => change({ members: next })} />
    {error && <p role="status" className="tg-warn">{error}</p>}
    <label className="tg-pick"><input type="checkbox" checked={draft.independent}
      onChange={e => set({ ...draft, independent: e.target.checked })} />
      我已核对来源，应报清单独立于实收明细，二者对应同一批次。</label>
    <label className="tg-pick"><input type="checkbox" checked={draft.complete}
      onChange={e => set({ ...draft, complete: e.target.checked })} />
      我有权签认本任务的所选解释，已核实全部项目及登记期间的完整应报清单。</label>
    <div className="tg-line">
      <button type="button" className="btn btn-primary" disabled={!request} onClick={() => request && submit(request)}>
        签认并登记解释 {option.index + 1}</button>
      {!request && !error && <p>请逐项签认，并确认来源和完整性。</p>}
    </div>
  </fieldset>
}

export function LearnRegistration({ item, view, blocked, submit }: {
  item: Data; view: Registration; blocked: boolean; submit: Submit
}) {
  const [selected, choose] = useState('')
  const [pending, setPending] = useState<'withdraw' | 'restore'>()
  const { receipt, period } = view
  const defer = selectionRequest(item, 'defer')
  return <fieldset disabled={blocked} className="tg-panel tg-stack">
    <legend>本任务登记 · {status[view.status]}</legend>
    <p>仅限本任务、所选执行条件和登记期间。任务所有人须通过已验证的管理员会话签认，明细和应报清单须来自独立上传的固定批次。服务端会重新核权。</p>
    <p>登记或恢复后须按同一期间重新试算。改选会替代原登记，正式使用仍需另行审核。</p>
    <dl className="tg-grid-list">
      <dt>任务</dt><dd><code>{item.id}</code> · 第 {item.revision} 版 · {item.zone}</dd>
      <dt>待决事项</dt><dd><code>{view.issue_id}</code></dd>
      <dt>选项版本</dt><dd><code>{view.version}</code></dd>
      {period && <><dt>{view.status === 'withdrawn' ? '原登记期间' : '登记期间'}</dt><dd>{period.start} 至 {period.end}（不含截止日）</dd></>}
      {receipt && <>
        <dt>最近回执</dt><dd>{kinds[receipt.kind] || receipt.kind} · 第 {receipt.revision} 版 · <code>{receipt.action_id}</code></dd>
        {receipt.registration_id && <><dt>登记编号</dt><dd><code>{receipt.registration_id}</code></dd></>}
        <dt>账本摘要</dt><dd><code>{receipt.head}</code></dd>
      </>}
    </dl>
    {view.options.map(o => <div key={o.id} className="tg-path tg-stack">
      <label className="tg-pick">
        {view.actions.includes('register') && <input name="learning_option" type="radio" value={o.id}
          checked={selected === o.id} onChange={() => { setPending(undefined); choose(o.id) }} />}
        <strong>解释 {o.index + 1} · {o.label}</strong>
        {o.id === view.confirmed_option && <span className="tg-pill">
          {view.status === 'withdrawn' ? '撤回的选项' : '当前登记选项'}</span>}
      </label>
      <p className="tg-meta">选项 <code>{o.id}</code></p>
      <Raw title="核对完整执行结构" data={o.execution} />
      {view.actions.includes('register') && selected === o.id
        ? <Sign item={item} option={o} submit={submit} />
        : <Raw title={'查看签认项目 · ' + o.items.length} data={o.items} />}
    </div>)}
    <div className="tg-line">
      {(['withdraw', 'restore'] as const).map(action => {
        const request = selectionRequest(item, action)
        if (!request) return null
        const label = kinds[action]
        return pending === action ? <div key={action} className="tg-note tg-stack">
          <p>{action === 'withdraw' ? '撤回后，原登记和试算不再用于送审。' : '恢复将重新核权，仍需重新试算。'}
            目标登记 <code>{receipt?.registration_id}</code></p>
          <div className="tg-line">
            <button type="button" className="btn btn-primary" onClick={() => submit(request)}>确认{label}</button>
            <button type="button" className="btn" onClick={() => setPending(undefined)}>取消</button>
          </div>
        </div> : <button key={action} type="button" className="btn"
          onClick={() => { choose(''); setPending(action) }}>{label}</button>
      })}
      {defer && <button type="button" className="btn" onClick={() => submit(defer)}>暂缓决定</button>}
    </div>
  </fieldset>
}
