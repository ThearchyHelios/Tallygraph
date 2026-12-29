import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { CheckCircle2, Code2, FilePlus2, Play, SquarePen } from 'lucide-react'
import { actionKey, submitDraft, operations, read, send, short, stamp, useJob, useRemote, uses, type Catalog, type Data, type Release } from './api'
import { ErrorLine, Field, Raw } from './common'
import { Learn, Compiled } from './Learn'
import { FromAsset, TableBuilder, type Sources } from './Sources'

function Impact({ item }: { item: Data }) {
  const levels: Record<string, string> = {
    new: '新口径', presentation: '展示修订', definition: '业务定义变化',
    binding: '绑定变化', evidence: '解释或证据变化', republish: '同版重发',
  }
  return <div className="tg-note">
    <strong>{levels[item.risk] ?? '影响类型待核对'}</strong> · 保留 {item.preserved_records} 份历史记录 · {item.pinned_watches.length} 个订阅仍固定旧版本
    <p>{item.changed.length ? '改动字段　' + item.changed.join('、') : '此次发布将生成新的批准事件。'}</p>
    <Raw title="核对物理来源及影响" data={item} />
  </div>
}

function Draft({ item, admin, reload, revise }: { item: Data; admin: boolean; reload: () => void; revise: (d: Data) => void }) {
  const [note, setNote] = useState('')
  const job = useJob()
  const review = (step: string) => job.run(async () => {
    await send('/drafts/' + item.id + '/review', { step, reason: note, fingerprint: item.fingerprint })
    setNote(''); reload()
  })
  const approvals = item.reviews
  const closed = approvals.reject || approvals.published
  return <div className="tg-stack">
    <div className="tg-line"><h2>{item.name}</h2>
      {!item.definition.program && !item.definition.provenance && <button className="btn btn-xs btn-ghost" type="button" onClick={() => revise(item.definition)}><SquarePen size={14} aria-hidden />复制修订</button>}
    </div>
    <p className="tg-meta">{item.author} · {stamp(item.created_at)} · {short(item.fingerprint)}</p>
    {item.trust_label && <strong>{item.trust_label}</strong>}
    {item.rendered_definition && <p>{item.rendered_definition}</p>}
    <Impact item={item.impact} />
    {item.definition.program && <Compiled program={item.definition.program} />}
    <Raw title={'业务模型 · ' + short(item.model_revision)} data={item.definition.model ?? item.definition} />
    <Raw title={'本地绑定 · ' + short(item.binding_revision)} data={item.definition.binding} />
    {Object.entries({ model: '业务定义', binding: '本地绑定', reject: '退回', published: '发布' }).map(([k, v]) =>
      approvals[k] && <div className="tg-line" key={k}>
        <b><CheckCircle2 size={14} aria-hidden /> {v}</b><span>{approvals[k].actor}</span>
        <span>{approvals[k].reason}</span><small>{stamp(approvals[k].at)}</small>
      </div>)}
    {!closed && <>
      <Field label="审核依据或退回理由">
        <input className="field" name="review" required maxLength={180} value={note} onChange={e => setNote(e.target.value)} />
      </Field>
      <div className="tg-line">
        {!approvals.model && <button className="btn btn-ghost" disabled={job.busy || !note.trim()} onClick={() => review('model')}>确认业务定义</button>}
        {admin && !approvals.binding && <button className="btn btn-ghost" disabled={job.busy || !note.trim()} onClick={() => review('binding')}>确认本地绑定</button>}
        <button className="btn btn-ghost" disabled={job.busy || !note.trim()} onClick={() => review('reject')}>退回</button>
        {admin && approvals.binding && approvals.model && <button className="btn btn-primary" disabled={job.busy}
          onClick={() => job.run(async () => { await send('/drafts/' + item.id + '/publish'); reload() })}>发布并启用</button>}
      </div>
      {!admin && <p className="tg-meta">绑定确认与发布由管理员完成。</p>}
    </>}
    {approvals.published && <Link className="tg-link" to={'/tally?release=' + approvals.published.details.release_id}>打开查询页</Link>}
    <ErrorLine message={job.error} />
  </div>
}

function Controls({ r, reload }: { r: Release; reload: () => void }) {
  const [why, reason] = useState('')
  const [disabled, setDisabled] = useState<string[]>(r.disabled)
  const job = useJob()
  const update = (paused: boolean) => job.run(async () => {
    await send('/releases/' + r.release_id + '/activate', { generation: r.generation, paused, disabled, reason: why })
    reload(); reason('')
  })
  return <details className="tg-details"><summary>启停、回退及用途控制</summary>
    <div className="tg-stack">
      <p>{r.active ? '仅影响后续动作，已封存原件继续按当前授权读取。' : '将此版本重新设为生效版本。新版本的原报仍可回查。'}</p>
      <fieldset className="tg-toggles"><legend>暂停以下操作</legend>
        {Object.entries(operations).map(([k, label]) => <label key={k}>
          <input name="operation" type="checkbox" checked={disabled.includes(k)}
            onChange={e => setDisabled(e.target.checked ? [...disabled, k] : disabled.filter(v => v !== k))} />
          {label}
        </label>)}
      </fieldset>
      <Field label="变更依据"><input name="reason" maxLength={180} className="field" value={why} onChange={e => reason(e.target.value)} /></Field>
      <div className="tg-line">
        <button className="btn btn-ghost" disabled={!why.trim() || job.busy} onClick={() => update(false)}>
          {r.active ? r.paused ? '恢复执行' : '应用控制' : '切回此版并启用'}
        </button>
        {r.active && !r.paused && <button className="btn btn-ghost" disabled={!why.trim() || job.busy} onClick={() => update(true)}>暂停此绑定</button>}
      </div>
      <ErrorLine message={job.error} />
    </div>
  </details>
}

export function Modeling({ catalog, refresh, reload }: { catalog: Catalog; refresh: number; reload: () => void }) {
  const [tab, setTab] = useState('learn')
  const navigate = useNavigate()
  const [text, setText] = useState('')
  const [notes, setNotes] = useState<string[]>([])
  const [draft, setDraft] = useState('')
  const [impact, setImpact] = useState<Data>()
  const [readers, setReaders] = useState('')
  const [purposes, setPurposes] = useState<string[]>(['explore', 'report'])
  const job = useJob()
  const source = useRemote<Sources>('/sources', refresh)
  const versions = useRemote<Catalog>('/catalog?history=true', refresh)
  const drafts = useRemote<{ drafts: Data[] }>('/drafts', refresh)
  const current = useRemote<Data>(draft ? '/drafts/' + draft : null, refresh)
  const load = (d: Data, messages: string[] = []) => {
    setText(JSON.stringify(d, null, 2)); setNotes(messages); setImpact(undefined); setTab('editor')
    setReaders((d.binding?.readers ?? []).join(', ')); setPurposes(d.binding?.uses ?? ['explore', 'report'])
    job.clear()
  }
  const edit = (raw: string) => {
    setText(raw); setImpact(undefined)
    try {
      const b = JSON.parse(raw).binding
      setReaders((b?.readers ?? []).join(', ')); setPurposes(b?.uses ?? ['explore', 'report'])
    } catch { /* submit reports malformed JSON */ }
  }
  const editBinding = (value: Data) => {
    try {
      const obj = JSON.parse(text)
      edit(JSON.stringify({ ...obj, binding: { ...obj.binding, ...value } }, null, 2))
    } catch { /* preserve incomplete JSON while typing */ }
  }
  const submit = () => job.run(async () => {
    const definition = JSON.parse(text)
    if (!impact) setImpact({ ...await send<Data>('/impact', definition), requestId: actionKey() })
    else {
      const row = await submitDraft('/drafts', { definition, previous: impact.previous }, impact.requestId)
      setImpact(undefined); setDraft(row.id); setTab('review'); reload()
    }
  })
  const list = versions.data?.releases ?? []
  const open = drafts.data?.drafts.filter(x => !x.reviews.published && !x.reviews.reject) ?? []
  const chosen = (key: string) => { setTab(key); job.clear(); if (key === 'review' && !draft) setDraft(open[0]?.id || '') }
  return <div className="tg-stack">
    <section className="tg-panel tg-stack">
      <div className="tg-tabs" role="group" aria-label="建模方式">
        {Object.entries({ learn: 'AI 业务学习', table: '从表建模', assets: '原生资产', editor: '定义编辑', review: `审核草案 · ${open.length}`, versions: '发布版本' })
          .map(([key, label]) => <button key={key} aria-pressed={key === tab} type="button" onClick={() => chosen(key)}>{label}</button>)}
      </div>
      <ErrorLine message={job.error || source.error || drafts.error || versions.error || current.error} />
      {tab === 'learn' && source.data && <Learn sources={source.data} refresh={refresh} reload={reload} review={id => { setDraft(id); setTab("review"); reload() }} />}
      {tab === 'table' && source.data && <TableBuilder sources={source.data.sources} load={load} />}
      {tab === 'assets' && source.data && <FromAsset sources={source.data} load={load} />}
      {(tab === 'table' || tab === 'assets') && <p className="tg-meta">没有合适的来源时，先到<Link to="/data" className="tg-link">数据目录</Link>接入表格或同步结构。</p>}
      {tab === 'editor' && <form className="tg-stack" method="post" aria-label="审核前编辑" action="/api/tally/impact"
        onSubmit={e => { e.preventDefault(); void submit() }}>
        <div className="tg-line"><h2>模型与绑定</h2>
          <a className="tg-link" href="/api/tally/schema" target="_blank" rel="noreferrer"><Code2 size={14} aria-hidden />字段格式</a>
          <label className="tg-link"><FilePlus2 size={14} aria-hidden />导入 JSON<input type="file" accept=".json" className="sr-only"
            onChange={e => { const file = e.target.files?.[0]; if (file) void job.run(async () => load(JSON.parse(await file.text()))) }} /></label>
        </div>
        {notes.map(m => <p className="tg-note" key={m}>{m}</p>)}
        <Field label="定义清单 · JSON">
          <textarea name="definition" required spellCheck={false} className="field tg-source" rows={20}
            placeholder="请从数据表、原生资产或已发布版本提取定义，也可粘贴完整 model 与 binding。"
            value={text} onChange={e => edit(e.target.value)} />
        </Field>
        {text && <>
          <Field label="获准的使用者账号（逗号分隔，留空仅搭建者）"><input name="readers" className="field"
            value={readers} onChange={e => { editBinding({ readers: e.target.value.split(/[,，]/).map(v => v.trim()).filter(Boolean) }); setReaders(e.target.value) }} /></Field>
          <fieldset className="tg-toggles"><legend>批准用途</legend>
            {Object.entries(uses).map(([k, label]) => <label key={k}>
              <input type="checkbox" name="uses" checked={purposes.includes(k)}
                onChange={e => editBinding({ uses: e.target.checked ? [...purposes, k] : purposes.filter(v => v !== k) })} />{label}
            </label>)}
          </fieldset>
        </>}
        {impact && <Impact item={impact} />}
        <div><button type="submit" className="btn btn-primary" disabled={job.busy}>{impact ? '提交审核' : '验证定义并预览影响'}</button></div>
      </form>}
      {tab === 'review' && <>
        <Field label="选择草案"><select name="draft" className="field" value={draft} onChange={e => setDraft(e.target.value)}>
          <option value="">选择最近的草案</option>
          {drafts.data?.drafts.map(x => <option key={x.id} value={x.id}>{x.name} · {short(x.id)} · {x.reviews.published ? '已发布' : x.reviews.reject ? '已退回' : '待审核'}</option>)}
        </select></Field>
        {current.data && <Draft key={draft} item={current.data} admin={catalog.admin} reload={reload} revise={load} />}
      </>}
      {tab === 'versions' && (!list.length ? <p>还没有已发布的版本。</p> : list.map(r =>
        <article className="tg-path tg-stack" key={r.release_id + r.generation}>
          <div className="tg-line"><b>{r.name} · v{r.version}</b><span className="tg-meta">{r.space_id} / {r.binding_key}</span>
            <span className="tg-pill">{!r.active ? '历史' : r.paused ? '已暂停' : '已生效'}</span>
            <div className="tg-actions">
              {r.learned ? r.active && !r.paused && <button type="button" className="tg-link" disabled={job.busy}
                onClick={() => job.run(async () => {
                  const study = await send<Data>('/releases/' + r.release_id + '/revise')
                  setTab('learn'); reload(); navigate('/tally/models?study=' + study.id)
                })}>从批准规则修订</button> : <button type="button" className="tg-link" onClick={() => job.run(async () => {
                const info = await read<Data>('/releases/' + r.release_id)
                load(info.manifest_data.definition, ['生成新修订时，既有分析仍保留原始定义和来源。'])
              })}>复制修订</button>}
              <a className="tg-link" download={r.object_id + '.json'} href={'/api/tally/templates/' + r.release_id}>导出模型</a>
              {r.active && <Link className="tg-link" to={'/tally?release=' + r.release_id}><Play size={13} aria-hidden />查询</Link>}
            </div>
          </div>
          <p>模型 {short(r.model_revision)} · 绑定 {short(r.binding_revision)} · 清单 {short(r.manifest)}</p>
          {catalog.admin && <Controls r={r} reload={reload} />}
        </article>))}
    </section>
  </div>
}
