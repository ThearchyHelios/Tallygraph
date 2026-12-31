import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import {
  Bot, CheckCircle2, CircleDashed, CircleX, ClipboardCheck, Code2, Download, FilePlus2,
  GitBranch, History, Layers, Network, Play, SearchX, SquarePen, Table2,
} from 'lucide-react'
import { actionKey, submitDraft, operations, read, send, short, stamp, useJob, useRemote, uses, type Catalog, type Data, type Release } from './api'
import { ErrorLine, Field, Raw } from './common'
import { Learn, Compiled, DefinitionReviewContext } from './Learn'
import { BatchModeling } from './BatchModeling'
import { FromAsset, TableBuilder, type Sources } from './Sources'
import { EmptyState, FilterBar, LifecycleStepper, SectionCard, StatusPill, type PillTone } from './ui/primitives'

const risks: Record<string, { label: string; tone: PillTone }> = {
  new: { label: '新口径', tone: 'accent' },
  presentation: { label: '展示修订', tone: 'good' },
  definition: { label: '业务定义变化', tone: 'caution' },
  binding: { label: '绑定变化', tone: 'danger' },
  evidence: { label: '解释或证据变化', tone: 'caution' },
  republish: { label: '同版重发', tone: 'neutral' },
}

function Impact({ item }: { item: Data }) {
  const risk = risks[item.risk] ?? { label: '影响类型待核对', tone: 'caution' }
  return <aside className="tg-gov-banner tg-gov-impact" data-tone={risk.tone} aria-label="发布影响">
    <div className="tg-line">
      <strong><GitBranch size={15} aria-hidden /> 发布影响</strong>
      <StatusPill tone={risk.tone}>{risk.label}</StatusPill>
      <span>保留 {item.preserved_records} 份历史记录 · {item.pinned_watches.length} 个订阅仍固定旧版本</span>
    </div>
    <p>{item.changed.length ? '改动字段　' + item.changed.join('、') : '此次发布将生成新的批准事件。'}</p>
    <Raw title="核对物理来源及影响" data={item} />
  </aside>
}

function ApprovalTrack({ reviews }: { reviews: Data }) {
  const ready = reviews.model && reviews.binding
  return <>
    <ol aria-label="双步签审与发布" className="tg-gov-approvals">
      {Object.entries({ model: '业务定义审批', binding: '本地绑定审批', published: '发布并启用' }).map(([key, label]) => {
        const event = reviews[key]
        const publish = key === 'published'
        const state = event ? publish ? '已发布' : '已确认' : reviews.reject ? '已终止'
          : publish ? ready ? '待发布' : '等待双步审批' : '待确认'
        return <li key={key} className="tg-gov-card" data-complete={!!event}>
          <div className="tg-gov-heading">
            <strong>{label}</strong>
            <StatusPill tone={event ? 'good' : reviews.reject ? 'neutral' : 'caution'}
              icon={event ? <CheckCircle2 size={14} aria-hidden /> : <CircleDashed size={14} aria-hidden />}>
              {state}
            </StatusPill>
          </div>
          {event && <>
            <p>{event.reason}</p>
            <small>{event.actor} · {stamp(event.at)}</small>
          </>}
        </li>
      })}
    </ol>
    {reviews.reject && <div className="tg-gov-banner" data-tone="danger">
      <strong><CircleX size={15} aria-hidden /> 已退回</strong>
      <p>{reviews.reject.reason}</p>
      <small>{reviews.reject.actor} · {stamp(reviews.reject.at)}</small>
    </div>}
  </>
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
  return <SectionCard title={item.name} icon={<ClipboardCheck size={18} aria-hidden />}
    subtitle={`${item.author} · ${stamp(item.created_at)} · ${short(item.fingerprint)}`}
    badge={item.trust_label && <StatusPill tone="accent">{item.trust_label}</StatusPill>}
    actions={!item.definition.program && !item.definition.provenance &&
      <button className="btn btn-sm" type="button" onClick={() => revise(item.definition)}><SquarePen size={14} aria-hidden />复制修订</button>}>
    <ApprovalTrack reviews={approvals} />
    {item.rendered_definition && <p>{item.rendered_definition}</p>}
    <Impact item={item.impact} />
    {item.definition.program && <Compiled program={item.definition.program} />}
    <Raw title={'业务模型 · ' + short(item.model_revision)} data={item.definition.model ?? item.definition} />
    <Raw title={'本地绑定 · ' + short(item.binding_revision)} data={item.definition.binding} />
    {!closed && <>
      <Field label="审核依据或退回理由">
        <input className="field" name="review" required maxLength={180} value={note} onChange={e => setNote(e.target.value)} />
      </Field>
      <div className="tg-line">
        {!approvals.model && <button className="btn btn-primary" disabled={job.busy || !note.trim()} onClick={() => review('model')}>确认业务定义</button>}
        {admin && !approvals.binding && <button className="btn" disabled={job.busy || !note.trim()} onClick={() => review('binding')}>确认本地绑定</button>}
        <button className="btn btn-danger" disabled={job.busy || !note.trim()} onClick={() => review('reject')}>退回</button>
        {admin && approvals.binding && approvals.model && <button className="btn btn-primary" disabled={job.busy}
          onClick={() => job.run(async () => { await send('/drafts/' + item.id + '/publish'); reload() })}>发布并启用</button>}
      </div>
      {!admin && <p className="tg-meta">绑定确认与发布由管理员完成。</p>}
    </>}
    {approvals.published && <Link className="tg-link" to={'/tally?release=' + approvals.published.details.release_id}>打开查询页</Link>}
    <ErrorLine message={job.error} />
  </SectionCard>
}

type ControlDraft = { open: boolean; why: string; disabled: string[] }

function Controls({ r, reload, draft, onDraft, onReset }: {
  r: Release
  reload: () => void
  draft?: ControlDraft
  onDraft: (next: ControlDraft) => void
  onReset: () => void
}) {
  const current: ControlDraft = draft ?? { open: false, why: '', disabled: r.disabled }
  const job = useJob()
  const update = (paused: boolean) => job.run(async () => {
    await send('/releases/' + r.release_id + '/activate', {
      generation: r.generation, paused, disabled: current.disabled, reason: current.why,
    })
    onReset()
    reload()
  })
  return <details className="tg-details" open={current.open}
    onToggle={e => onDraft({ ...current, open: e.currentTarget.open })}>
    <summary>启停、回退及用途控制</summary>
    <div className="tg-stack">
      <p>{r.active ? '仅影响后续动作，已封存原件继续按当前授权读取。' : '将此版本重新设为生效版本。新版本的原报仍可回查。'}</p>
      <fieldset className="tg-toggles"><legend>暂停以下操作</legend>
        {Object.entries(operations).map(([k, label]) => <label key={k}>
          <input name="operation" type="checkbox" checked={current.disabled.includes(k)}
            onChange={e => onDraft({
              ...current,
              disabled: e.target.checked ? [...current.disabled, k] : current.disabled.filter(v => v !== k),
            })} />
          {label}
        </label>)}
      </fieldset>
      <Field label="变更依据"><input name="reason" maxLength={180} className="field" value={current.why}
        onChange={e => onDraft({ ...current, why: e.target.value })} /></Field>
      <div className="tg-line">
        <button className="btn btn-ghost" disabled={!current.why.trim() || job.busy} onClick={() => update(false)}>
          {r.active ? r.paused ? '恢复执行' : '应用控制' : '切回此版并启用'}
        </button>
        {r.active && !r.paused && <button className="btn btn-ghost" disabled={!current.why.trim() || job.busy} onClick={() => update(true)}>暂停此绑定</button>}
      </div>
      <ErrorLine message={job.error} />
    </div>
  </details>
}

const releaseStates = {
  active: { label: '已生效', tone: 'good' },
  paused: { label: '已暂停', tone: 'caution' },
  history: { label: '历史', tone: 'neutral' },
} as const

const releaseState = (r: Release) => !r.active ? 'history' : r.paused ? 'paused' : 'active'

function Versions({ releases, admin, reload, revise, busy }: {
  releases: Release[]; admin: boolean; reload: () => void; revise: (r: Release) => void; busy: boolean
}) {
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  const [drafts, setDrafts] = useState<Record<string, ControlDraft>>({})
  const search = query.trim().toLowerCase()
  const visible = releases.filter(r => (filter === 'all' || releaseState(r) === filter) &&
    [r.name, r.binding_key].some(v => v?.toLowerCase().includes(search)))
  if (!releases.length) return <EmptyState icon={<History size={20} />} title="还没有已发布的版本。" />
  return <>
    <FilterBar query={query} onQuery={setQuery} placeholder="搜索指标名称或绑定键"
      options={[{ id: 'all', label: '全部' }, ...Object.entries(releaseStates).map(([id, { label }]) => ({ id, label }))]}
      active={filter} onSelect={setFilter} countText={`${visible.length} / ${releases.length} 个版本`} />
    {!visible.length && <EmptyState icon={<SearchX size={20} />} title="没有匹配的版本"
      action={<button type="button" className="tg-link" onClick={() => { setQuery(''); setFilter('all') }}>清除筛选</button>} />}
    {visible.map(r => {
      const key = r.release_id + '/' + r.generation
      const status = releaseStates[releaseState(r)]
      return <article className="tg-section-card tg-gov-release" key={key}>
        <div className="tg-gov-heading">
          <div>
            <div className="tg-line"><h3>{r.name} · v{r.version}</h3><StatusPill tone={status.tone}>{status.label}</StatusPill></div>
            <p className="tg-meta">{r.space_id} / {r.binding_key}</p>
          </div>
          <div className="tg-line">
            {(!r.learned || (r.active && !r.paused)) &&
              <button type="button" className="tg-link" disabled={busy} onClick={() => revise(r)}>
                <SquarePen size={14} aria-hidden />{r.learned ? '从批准规则修订' : '复制修订'}
              </button>}
            <a className="tg-link" download={r.object_id + '.json'} href={'/api/tally/templates/' + r.release_id}>
              <Download size={14} aria-hidden />导出模型
            </a>
            {r.active && <Link className="btn btn-sm" to={'/tally?release=' + r.release_id}><Play size={13} aria-hidden />查询</Link>}
          </div>
        </div>
        <div className="tg-gov-facts">
          <span>模型 <code>{short(r.model_revision)}</code></span>
          <span>绑定 <code>{short(r.binding_revision)}</code></span>
          <span>清单 <code>{short(r.manifest)}</code></span>
        </div>
        {admin && <Controls r={r} reload={reload} draft={drafts[key]}
          onDraft={next => setDrafts(prev => ({ ...prev, [key]: next }))}
          onReset={() => setDrafts(prev => { const next = { ...prev }; delete next[key]; return next })} />}
      </article>
    })}
  </>
}

const tabs = [
  { id: 'learn', label: 'AI 业务学习', icon: Bot },
  { id: 'batch', label: '批量跨库建模', icon: Network },
  { id: 'table', label: '从表建模', icon: Table2 },
  { id: 'assets', label: '原生资产', icon: Layers },
  { id: 'editor', label: '定义编辑', icon: Code2 },
  { id: 'review', label: '审核草案', icon: ClipboardCheck },
  { id: 'versions', label: '发布版本', icon: History },
]

export function Modeling({ catalog, refresh, reload }: { catalog: Catalog; refresh: number; reload: () => void }) {
  const [tab, setTab] = useState('learn')
  const [batchId, setBatchId] = useState('')
  const [params] = useSearchParams()
  const location = useLocation()
  const activeTab = useRef<HTMLButtonElement>(null)
  // Following a study link can revisit the very same study from another tab.
  useEffect(() => {
    if (params.get('study')) setTab('learn')
  }, [params, location.key])
  useEffect(() => {
    activeTab.current?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
  }, [tab])
  const [reviewing, setReviewing] = useState(false)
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
  const revise = (r: Release) => job.run(async () => {
    if (r.learned) {
      const study = await send<Data>('/releases/' + r.release_id + '/revise')
      setTab('learn'); reload(); navigate('/tally/models?study=' + study.id)
    } else {
      const info = await read<Data>('/releases/' + r.release_id)
      load(info.manifest_data.definition, ['生成新修订时，既有分析仍保留原始定义和来源。'])
    }
  })
  const open = drafts.data?.drafts.filter(x => !x.reviews.published && !x.reviews.reject) ?? []
  const review = (id: string) => { setDraft(id); setTab('review'); reload() }
  const chosen = (key: string) => { setTab(key); job.clear(); if (key === 'review' && !draft) setDraft(open[0]?.id || '') }
  const step = tab === 'versions' ? 3 : tab === 'review' ? 2 : tab === 'editor' || (tab === 'learn' && reviewing) ? 1 : 0
  return <div className="tg-stack tg-gov">
    <div className="tg-gov-journey">
      <LifecycleStepper label="建模与发布流程" steps={[
        { id: 'source', label: '选择来源与建模', detail: 'AI 学习、批量跨库、表或资产' },
        { id: 'definition', label: '核对定义与影响', detail: '审核包或定义清单' },
        { id: 'review', label: '双步签审', detail: drafts.data ? `${open.length} 份草案待审核` : '业务定义与本地绑定' },
        { id: 'versions', label: '已发布版本管理', detail: '查询、修订与启停' },
      ].map((s, i) => ({ ...s, state: i === step ? 'current' : i < step ? 'done' : 'upcoming' }))} />
      <div className="tg-tabs tg-batch-tabs" role="group" aria-label="建模方式">
        {tabs.map(({ id, label, icon: Icon }) =>
          <button key={id} ref={id === tab ? activeTab : undefined} aria-pressed={id === tab} type="button" onClick={() => chosen(id)}>
            <Icon size={15} aria-hidden />{label}{id === 'review' && ' · ' + open.length}
          </button>)}
      </div>
    </div>
    <ErrorLine message={job.error || source.error || drafts.error || versions.error || current.error} />
    {tab === 'learn' && source.data && <DefinitionReviewContext.Provider value={setReviewing}>
      <Learn sources={source.data} refresh={refresh} reload={reload} review={review} />
    </DefinitionReviewContext.Provider>}
    {tab === 'batch' && <BatchModeling catalog={catalog} refresh={refresh} review={review}
      initialId={batchId} onSelect={setBatchId} />}
    {tab === 'table' && source.data && <TableBuilder sources={source.data.sources} load={load} />}
    {tab === 'assets' && source.data && <FromAsset sources={source.data} load={load} />}
    {(tab === 'table' || tab === 'assets') && <p className="tg-meta">没有合适的来源时，先到<Link to="/data" className="tg-link">数据目录</Link>接入表格或同步结构。</p>}
    {tab === 'editor' && <form className="tg-section-card" method="post" aria-label="审核前编辑" action="/api/tally/impact"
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
      {!draft && drafts.data && !open.length && <EmptyState icon={<ClipboardCheck size={20} />} title="暂无待审核草案"
        description={drafts.data.drafts.length ? '从上方列表中选择已发布或已退回的草案，查看签审记录。' : '提交定义后，可在这里分别审批业务定义和本地绑定。'} />}
    </>}
    {tab === 'versions' && versions.data && <Versions releases={versions.data.releases}
      admin={catalog.admin} reload={reload} revise={revise} busy={job.busy} />}
  </div>
}
