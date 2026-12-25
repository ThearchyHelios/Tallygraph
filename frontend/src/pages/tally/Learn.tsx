import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { read, send, useJob, useRemote, type Data } from './api'
import { ErrorLine, Field, Raw } from './common'
import type { Sources } from './Sources'

export function ModelChoice({ providers, value, change }: {
  providers: Data[]; value: Data; change: (v: Data) => void
}) {
  const selected = providers.find(p => p.id === value.provider && p.destination === value.destination)
  return <div className="tg-stack">
    <Field label="允许使用的模型"><select className="field" value={selected?.id || ''} onChange={e => {
      const p = providers.find(p => p.id === e.target.value)
      change({ provider: p?.id, destination: p?.destination, approved: false })
    }}>
      <option value="">{providers.length ? '选择接入' : '请先在设置中启用真实模型'}</option>
      {providers.map(p => <option key={p.id} value={p.id}>{p.name} · {p.model} · {p.host}</option>)}
    </select></Field>
    {selected && <label className="tg-pick"><input type="checkbox" checked={!!value.approved}
      onChange={e => change({ ...value, approved: e.target.checked })} />
      我有权将本次材料、问题、目录及必要的受限探查摘要交给 {selected.host}，允许模型在只读范围内探查</label>}
  </div>
}

export function scopeText(expr: Data[][] = []) {
  return expr.map(g => '(' + g.map(t => t.field + ' ' + ({
    eq: '=', ne: '≠', lt: '<', le: '≤', gt: '>', ge: '≥', in: '属于', not_in: '排除', is_null: '为空', present: '非空',
  } as Data)[t.op] + ' ' + t.values.join('、')).join(' 且 ') + ')').join(' 或 ') || '无附加限制'
}
function term(t: Data) {
  return (t.op === 'sum' ? '求和 ' + t.field : '计数') + ' · ' + scopeText(t.where)
}

export function Learn({ sources, refresh, reload, review }: {sources: Sources; refresh: number; reload: () => void; review: (id: string) => void}) {
  const job = useJob()
  const [item, set] = useState<Data>()
  const [text, edit] = useState('')
  const [consent, choose] = useState<Data>({})
  const [picked, select] = useState<string[]>([])
  const index = useRemote<Data>('/learning', refresh)
  const [params] = useSearchParams()
  const initial = params.get('study')
  useEffect(() => {
    if (initial) void job.run(async () => set(await read<Data>('/learning/' + encodeURIComponent(initial))))
  }, [initial])
  const catalog = useRemote<Data>('/catalog', refresh)
  const [zone, pickZone] = useState(Intl.DateTimeFormat().resolvedOptions().timeZone)
  const [latest, repin] = useState(false)
  const revise = (release: string) => job.run(async () => {
    set(await send<Data>('/releases/' + release + '/revise', { refresh: latest }))
    choose({}); edit(''); reload()
  })
  const tables = sources.sources.flatMap(s => Object.keys(s.tables).map(table =>
    ({ name: s.name, table, source_id: s.id, id: s.id + '/' + table })))
  const submit = () => job.run(async () => {
    const next = item ? await send<Data>('/learning/' + item.id + '/answer', {
      revision: item.revision, response: text, consent,
    }) : await send<Data>('/learning', { consent, zone, materials: text,
      sources: tables.filter(t => picked.includes(t.id)).map(({ table, source_id }) => ({ table, source_id })) })
    set(next); edit(''); reload()
    if (next.proposal && next.proposal.roster) {
      const result = await send<Data>('/learning/' + next.id + '/trial', { revision: next.revision })
      set(result); reload()
    }
  })
  const proposal = item?.proposal
  return <div className="tg-stack">
    <div className="tg-line"><h2>从业务资料学习</h2>
      <select className="field" aria-label="继续建模" disabled={job.busy} value={item?.id || ''}
        onChange={e => { const id = e.target.value; void job.run(async () => {
          set(id ? await read<Data>('/learning/' + id) : undefined); edit(''); choose({})
        }) }}>
        <option value="">新建任务</option>
        {index.data?.tasks.map((t: Data) => <option key={t.id} value={t.id}>{t.name} · 第 {t.revision} 版</option>)}
      </select>
    </div>
    {!item && catalog.data?.releases.some((r: Data) => r.learned) && <details className="tg-details">
      <summary>修订已有业务定义</summary>
      <label><input type="checkbox" checked={latest} onChange={e => repin(e.target.checked)} />
        重新绑定同来源的最新批次（默认保留原快照）</label>
      <div className="tg-line">{catalog.data.releases.filter((r: Data) => r.learned && !r.paused)
        .map((r: Data) => <button className="btn" key={r.release_id} disabled={job.busy}
          onClick={() => revise(r.release_id)}>修订 {r.name} · v{r.version}</button>)}</div>
    </details>}
    {!item && <Field label="业务日期所属时区（IANA，需使用已归期的日期列）">
      <input className="field" value={zone} onChange={e => pickZone(e.target.value)} /></Field>}
    {!item && <fieldset className="tg-toggles"><legend>选择授权资料表，含明细和独立应报依据</legend>
      {tables.map(t => <label key={t.id}><input type="checkbox" checked={picked.includes(t.id)}
        onChange={e => select(e.target.checked ? [...picked, t.id] : picked.filter(k => k !== t.id))} />
        {t.name} · {t.table}</label>)}
      {!tables.length && <span>请先在数据目录接入只读表。</span>}
    </fieldset>}
    {item && <>
      {item.base && <div className="tg-note">修订 {item.base.name}　{item.base.rule.meaning}
        <Raw title="原批准规则及本地映射" data={item.base} /></div>}
      {item.lead && <p className="tg-warn">调查待核问题，仅供追问　{item.lead}</p>}
      <details className="tg-details"><summary>查阅原始材料与历次回答</summary>
        <p style={{whiteSpace: 'pre-wrap'}}>{item.materials}</p></details>
      {proposal && <>
        <h2>{proposal.name} · {proposal.unit}</h2>
        <p>明细 {item.tables[proposal.fact.table].name} · 按 {proposal.fact.day} 归期 {item.zone} · 身份 {proposal.fact.keys.join('、')} ·
          应报依据 {proposal.roster ? item.tables[proposal.roster.table].name : '尚缺'}</p>
        {proposal.variants.map((v: Data, i: number) => <div className="tg-note" key={i}>
          <strong>{i+1}　{v.meaning}</strong>
          <p>依据　「{v.quote}」</p>
          <p>总体　{scopeText(v.population)}</p>
          <p>{v.right ? '分子' : '计算'}　{term(v.left)}</p>
          {v.right && <p>分母　{term(v.right)}</p>}
        </div>)}
        {proposal.unresolved.map((v: string) => <p className="tg-warn" key={v}>{v}</p>)}
      </>}
      {proposal && !job.busy && <Trial key={item.id + item.revision} item={item} update={v => { set(v); reload() }} review={review} />}
      {item.question && <p className="tg-warn">{item.question}</p>}
      <Raw title="模型、工具调用与证据位置" data={{ audit: item.audit, probes: item.probes, locations: item.locations }} />
    </>}
    <Field label={item ? '用业务语言回答或纠正' : '业务资料与希望建立的概念'}>
      <textarea className="field" value={text} rows={6} onChange={e => edit(e.target.value)} />
    </Field>
    <ModelChoice providers={index.data?.providers || []} value={consent} change={choose} />
    <ErrorLine message={index.error || job.error} />
    <div><button className="btn btn-primary" disabled={job.busy || !text.trim() || !consent.approved || (!item && !picked.length)}
      onClick={submit}>{job.busy ? '正在核对资料与试算候选…' : item ? '结合回答重新建模' : '开始学习'}</button></div>
  </div>
}



function Types({ domains }: { domains?: Data }) {
  if (!domains) return null
  const labels: Data = { number: '精确数值', identity: '身份', text: '文本', boolean: '布尔', date: '业务日', code: '编码' }
  return <p>字段解释　{Object.entries(domains).map(([k, v]) =>
    k + '（' + v.physical + ' → ' + labels[v.kind] + '）').join('、')}</p>
}

export function Compiled({ program }: {program: Data}) {
  const { rule, evidence } = program
  return <div className="tg-note"><strong>{rule.meaning}</strong>
    <p>原文　{rule.quote}</p><p>业务裁决　{evidence.basis}</p>
    <p>统计总体　{scopeText(rule.population)}</p><Types domains={program.domains} />
    <p>{rule.right ? '分子' : '计算'}　{term(rule.left)}</p>
    {rule.right && <p>分母　{term(rule.right)}</p>}
    <p>独立应报依据　{program.sources[program.roster.table].table} · 按 {program.roster.day} 与 {program.roster.keys.join('、')} 核对</p>
    <Raw title="知识来源、逐项计入与试算依据" data={program} />
  </div>
}

function Trial({ item, update, review }: {item: Data; update: (v: Data) => void; review: (id: string) => void}) {
  const [basis, explain] = useState('')
  const [independent, affirm] = useState(false)
  const [readers, allow] = useState<string>((item.readers || []).join(','))
  const [index, pick] = useState(0)
  const [impact, preview] = useState<Data>()
  const [start, from] = useState(''), [end, until] = useState('')
  const job = useJob()
  const path = '/learning/' + item.id
  const { revision } = item
  const f = item.trial?.feedback
  const [matches, match] = useState<Record<string, string>>({})
  const previous = f?.previous_fields || {}
  const continuity = item.previous ? Object.fromEntries(Object.keys(f?.results[index]?.types || {}).map(k =>
    [k, (matches[k] ?? (Object.hasOwn(previous, k) ? k : '')) || null])) : undefined
  const decision = { revision, basis, independent, continuity, readers: readers.split(',').map(v => v.trim()).filter(Boolean), index }
  const run = () => job.run(async () => update(await send<Data>(path + '/trial', { revision, period: start ? {start, end} : null })))
  return <div className="tg-stack">
    <div className="tg-line">
      <Field label="试算起日（默认从清单取最近一年内的范围）"><input className="field" type="date" value={start} onChange={e => from(e.target.value)} /></Field>
      <Field label="截止日（不含）"><input className="field" type="date" value={end} onChange={e => until(e.target.value)} /></Field>
      <button className="btn" disabled={job.busy || !!start !== !!end} onClick={run}>同批数据试算全部解释</button>
    </div>
    {f && <>
      <p>{f.period.start} 至 {f.period.end}（不含）· {f.different} 个对象日计入不同</p>
      {f.prior && <p>原发布同批试算　{f.prior.display || f.prior.issue?.message}（计入差异中最后一项为原发布）</p>}
      {f.changed_batch_or_mapping && <p className="tg-warn">来源批次或身份映射改变，不将数值变化单独归于规则。</p>}
      {f.results.map((r: Data, i: number) => <div key={i} className="tg-note">
        {r.issue ? <><p className="tg-warn">{r.issue.message}</p><Raw title="待补材料" data={r.issue} /></> :
          <label><input type="radio" checked={i === index} onChange={() => { pick(i); preview(undefined) }} />
            采用解释 {i+1}　<strong>{r.display}</strong>　{r.inputs.left.value}{r.inputs.right && ' ÷ ' + r.inputs.right.value}
            <Types domains={r.types} />
            {r.proof.zeros && <p>总体 {r.proof.population} · 各项均无资格 {r.proof.ineligible} · 各输入的实际零值 {Object.values(r.proof.zeros).join(' / ')}</p>}
            <p>应报 {r.proof.expected} · 实收 {r.proof.observed} · 实际计入 {r.proof.qualified.left}
              {r.inputs.right && ' / ' + r.proof.qualified.right} 条</p>
          </label>}
      </div>)}
      {f.examples.map((r: Data) => <p key={JSON.stringify(r.key)}>{r.key.join(' · ')}　{r.inclusion.map((x: Data, i: number) =>
        (i === f.results.length ? '原发布' : '解释' + (i + 1)) + ' ' + (x?.scope ? (x.left ? '第一项计入' : '第一项排除') +
          (x.right === undefined ? '' : x.right ? '，分母计入' : '，分母排除') : '未计入或待核')).join(' / ')}</p>)}
      {!item.proposal.unresolved.length && !f.results[index].issue && <div className="tg-stack" onChange={() => preview(undefined)}>
        {continuity && <fieldset><legend>逐项确认沿用的业务身份</legend>
          <p>仅当含义、日期或对象身份、成员编码规则延续时选择原字段。即使同名，含义改变也要选择新含义。应报名册的键按顺序一一对应。</p>
          {Object.entries(continuity).map(([k, v]) => <Field key={k} label={k + ' · ' + f.results[index].types[k].kind}>
            <select value={v || ''} onChange={e => { match({...matches, [k]: e.target.value}); affirm(false) }}>
              <option value="">新含义</option>
              {Object.keys(previous).map(old => <option key={old} value={old}>{old} · {previous[old]}</option>)}
            </select></Field>)}
        </fieldset>}
        <Field label="选择依据与同批数据的确认说明"><input className="field" maxLength={180} value={basis} onChange={e => explain(e.target.value)} /></Field>
        <Field label="开放给这些用户名（逗号分隔，默认仅搭建者和管理员）"><input className="field" value={readers} onChange={e => allow(e.target.value)} /></Field>
        <label><input type="checkbox" checked={independent} onChange={e => affirm(e.target.checked)} /> 我已核对业务身份及成员等价关系、字段类型及转换、总体与各项计入规则、业务日期与范围。应报清单来自独立依据，与明细属于同一批次。</label>
        {impact && <><p>预计保留 {impact.preserved_records} 份历史记录。变动项　{impact.changed.join('、')}</p>
          <Raw title="查看绑定与影响范围" data={impact} /></>}
        <button className="btn" disabled={job.busy || !basis.trim() || !independent} onClick={() => job.run(async () => {
          if (!impact) preview(await send<Data>(path + '/impact', decision))
          else review((await send<Data>(path + '/draft', decision)).id)
        })}>{impact ? '送交业务与绑定审核' : '预览影响'}</button>
      </div>}
    </>}
    <ErrorLine message={job.error} />
  </div>
}
