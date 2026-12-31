import { useState } from 'react'
import { AlertTriangle, Calculator, FileCheck2, ScanSearch } from 'lucide-react'
import { actionKey, submitDraft, periodText, send, type Data } from './api'
import { Field, Raw, Table } from './common'
import { Instant, TrustBadge } from './Temporal'
import { registrationView, type Option } from './LearnSelection'
import { SectionCard, StatusPill } from './ui/primitives'

export function Types({ domains }: { domains?: Data }) {
  if (!domains) return null
  const labels: Data = { number: '精确数值', identity: '身份', text: '文本', boolean: '布尔', date: '业务日', code: '编码' }
  return <div className="tg-gov-chips"><span>字段解释</span>{Object.entries(domains).map(([k, v]) =>
    <StatusPill key={k}>{k}（{v.physical} → {labels[v.kind] ?? '待核对'}）</StatusPill>)}</div>
}

const pairLabels: Record<string, string> = {
  same_observed: '本期相同，逻辑等价未知', different: '有差异',
  incomparable: '不可比', missing_evidence: '缺证或求值未完成',
}
const gapLabels: Record<string, string> = {
  uncovered_days: '缺应报依据的日期', missing: '应报未收', extra: '清单外实收',
  duplicates: '实收身份重复', duplicate_obligations: '应报身份重复',
}
const nameOf = (id: number | 'prior', confirmed: boolean) =>
  id === 'prior' ? '原发布' : confirmed ? '登记执行稿' : '解释 ' + (id + 1)

function Inclusion({ state }: { state?: Data | null }) {
  if (!state) return <>待核验</>
  if (!state.population) return <>不在总体</>
  if (!state.scope) return <>不在本次范围</>
  const input = (key: string) => state[key] ? '计入 ' + (state.values?.[key] ?? '（值待核）') : '条件不符'
  return state.right === undefined ? <>{input('left')}</> :
    <>分子{input('left')}<small>分母{input('right')}</small></>
}

function Comparison({ feedback: f, confirmed }: { feedback: Data; confirmed: boolean }) {
  const names = f.results.map((_: Data, i: number) => nameOf(i, confirmed))
  if (f.prior) names.push(nameOf('prior', confirmed))
  return <>
    {f.comparisons?.map((pair: Data, i: number) => <div key={i} className="tg-gov-card">
      <div className="tg-line">
        <b>{nameOf(pair.a, confirmed)} → {nameOf(pair.b, confirmed)}</b>
        <StatusPill tone={pair.status === 'same_observed' ? 'neutral' : 'caution'}>{pairLabels[pair.status] || '待核对'}</StatusPill>
        {pair.totals && <b>{pair.totals.join(' → ')}</b>}
      </div>
      {pair.rule_changes?.length > 0 && <p>规则写法不同的部分　{pair.rule_changes.join('、')}</p>}
      <p>{pair.impact}</p>
      {pair.inputs && <p>{pair.inputs.right ? '分子' : '输入合计'}　{pair.inputs.left.join(' → ')}
        {pair.inputs.right && '　分母　' + pair.inputs.right.join(' → ')}</p>}
    </div>)}
    {!f.comparisons && f.changed_batch_or_mapping &&
      <p className="tg-warn">来源批次或身份映射改变，不能把数值变化单独归于规则。</p>}
    {f.examples?.length > 0 && <>
      <h3>成员与输入差异 · {f.different} 个对象日中列出 {f.examples.length} 个</h3>
      <Table title="逐对象日比较计入资格与输入值" headers={['日期与身份', ...names]}>
        {f.examples.map((r: Data) => <tr key={JSON.stringify(r.key)}>
          <th scope="row">{r.key.join(' · ')}</th>
          {r.inclusion.map((entry: Data | null, i: number) => <td key={i}><Inclusion state={entry} /></td>)}
        </tr>)}
      </Table>
    </>}
    {f.different > 0 && !f.examples?.length && <p>有 {f.different} 个对象日存在差异，身份过长，未列出样件。</p>}
  </>
}

function Result({ result: r, name }: { result: Data; name: string }) {
  if (r.issue) return <div className="tg-gov-banner" data-tone="caution">
    <div className="tg-line"><b>{name}</b>
      <StatusPill tone="caution" icon={<AlertTriangle size={13} aria-hidden />}>核对未通过</StatusPill>
    </div>
    <p>{r.issue.message}</p>
    {r.issue.proof && <p>应报 {r.issue.proof.expected} · 实收 {r.issue.proof.observed}</p>}
    {Object.entries(gapLabels).map(([key, label]) => r.issue.proof?.differences?.[key] > 0 &&
      <p key={key}>{label}　{r.issue.proof.differences[key]}
        {r.issue.examples?.[key]?.length > 0 && <span>　样件　{r.issue.examples[key].map(
          (v: string | string[]) => Array.isArray(v) ? v.join(' · ') : v).join('，')}</span>}</p>)}
    <Raw title="核对失败原因与待补材料" data={r.issue} />
  </div>
  if (r.proof.assurance && r.proof.qualified == null) return <div className="tg-gov-result">
    <div className="tg-line"><b>{name}</b><strong>{r.display}</strong><TrustBadge label={r.proof.assurance.achieved_level} /></div>
    {Object.values<Data>(r.proof.assurance.fact_proofs ?? {}).map(p => <div key={p.fact_id}>
      <p>事实 {p.fact_id} · 实收 {p.raw_row_count} 条 · 已核实空日 {p.verified_empty_days.length} 天</p>
      {p.join_proofs.map((j: Data) => <p key={j.edge_id}>角色 {j.role} · 匹配 {j.joined_rows - j.unmatched_rows} 条 · 未匹配 {j.unmatched_rows} 条</p>)}
    </div>)}
  </div>
  return <div className="tg-gov-result">
    <div className="tg-line"><b>{name}</b><strong>{r.display}</strong>
      <span>{r.inputs.left.value}{r.inputs.right && ' ÷ ' + r.inputs.right.value}</span></div>
    <p>{r.proof.expected == null ? '无独立清单' : '应报 ' + r.proof.expected} · 实收 {r.proof.observed} · 实际计入 {r.proof.qualified.left}
      {r.inputs.right && ' / ' + r.proof.qualified.right} 条</p>
    {r.proof.assurance?.verified_empty_days?.length > 0 &&
      <p>已核实零业务日　{r.proof.assurance.verified_empty_days.join('、')}</p>}
    {r.proof.batch && <div className="tg-line">每日控制数覆盖 {r.proof.batch.received} / {r.proof.batch.days} 天
      <StatusPill tone={r.proof.batch.matched ? 'good' : 'caution'}>
        {r.proof.batch.matched ? '逐日相符' : '存在差异，按探索结果处理'}
      </StatusPill>
    </div>}
    {r.proof.zeros && <p>总体 {r.proof.population} · 各项均无资格 {r.proof.ineligible} · 各输入实际零值 {Object.values(r.proof.zeros).join(' / ')}</p>}
    <Types domains={r.types} />
  </div>
}

type Run = (fn: () => Promise<unknown>) => Promise<void>
type Props = {
  item: Data; run: Run; review: (id: string) => void
  blocked: boolean; uncertain?: Data
  manual: (path: string, body: Data) => Promise<void>
}

const levelNames: Record<string, string> = {
  L1: 'L1 探索，仅描述可见数据',
  L2: 'L2 逐日批次控制数相符，成员身份未获独立核对',
  L3: 'L3 已核实独立清单和成员身份',
}

function Explore({ item, option, version, blocked, submit }: {
  item: Data; option: Option; version: string; blocked: boolean; submit: (v: Data) => void
}) {
  const [start, from] = useState(''), [end, until] = useState('')
  const [at, setAt] = useState('')
  const [table, select] = useState(''), [day, date] = useState(''), [count, total] = useState('')
  const [signed, sign] = useState(false)
  const pending: Data[] = item.progress.retained || []
  const [retained, keep] = useState<string[]>([])
  const choices = Object.keys(item.tables).filter(t =>
    item.tables[t].source_id !== item.tables[option.execution.fact.table].source_id)
  const columns = Object.keys(item.tables[table]?.columns || {})
  const ready = start && end && start < end && (!table || (day && count && day !== count)) &&
    pending.every(u => retained.includes(u.id)) && (!pending.length || !table)
  return <fieldset className="tg-stack tg-gov-card" disabled={blocked}>
    <legend>确认探索范围</legend>
    <p className="tg-gov-banner" data-tone="caution">当前没有独立应报清单。只计算可见记录，不能据此送审或发布。</p>
    <div className="tg-dates">
      <Field label="起日"><input type="date" className="field" value={start} onChange={e => { from(e.target.value); sign(false) }} /></Field>
      <Field label="截止日（不含）"><input type="date" className="field" value={end} onChange={e => { until(e.target.value); sign(false) }} /></Field>
    </div>
    {option.execution.fact.known_at_col && <Instant label="知识时点（选填）" value={at}
      onChange={value => { setAt(value); sign(false) }} />}
    {pending.map(u => <label key={u.id} className="tg-pick">
      <input type="checkbox" checked={retained.includes(u.id)} onChange={e => {
        keep(e.target.checked ? [...retained, u.id] : retained.filter(id => id !== u.id))
        sign(false)
      }} />
      保留以下未决项，仅核算当前假设下的可见记录。{u.text}
    </label>)}
    {!pending.length && !option.execution.semantic_projection && <Field label="另选批次控制表（可选）"><select className="field" value={table}
      onChange={e => { select(e.target.value); date(''); total(''); sign(false) }}>
      <option value="">只看实收</option>
      {choices.map(k => <option key={k} value={k}>{k} · {item.tables[k].table}</option>)}
    </select></Field>}
    {table && <div className="tg-dates">
      <Field label="控制表业务日"><select className="field" value={day} onChange={e => { date(e.target.value); sign(false) }}>
        <option value="">请选择日期列</option>{columns.map(c => <option key={c}>{c}</option>)}
      </select></Field>
      <Field label="控制表每日应收行数"><select className="field" value={count} onChange={e => { total(e.target.value); sign(false) }}>
        <option value="">请选择数量列</option>{columns.map(c => <option key={c}>{c}</option>)}
      </select></Field>
    </div>}
    <p>{option.label}</p>
    <label className="tg-pick"><input type="checkbox" checked={signed} disabled={!ready}
      onChange={e => sign(e.target.checked)} />我已核对执行定义、期间和来源用途，仅用于本次探索。</label>
    <div><button type="button" className="btn" disabled={!signed || !ready} onClick={() =>
      submit({ revision: item.revision, period: { start, end }, ...(at && { as_of: new Date(at).toISOString() }), observation: {
        option_id: option.id, version, item_ids: option.items.map(x => x.id),
        batch: table ? { table, day, count } : null, retained: pending.map(u => u.id),
      } })}>确认范围并试算</button></div>
  </fieldset>
}

export function LearnTrial({ item, run, manual, review, blocked, uncertain }: Props) {
  return <ScopedTrial key={item.id + '/' + item.revision} {...{ item, run, manual, review, blocked, uncertain }} />
}

function ScopedTrial({ item, run, manual, review, blocked, uncertain }: Props) {
  const [start, from] = useState(''), [end, until] = useState('')
  const [at, setAt] = useState('')
  const extended = !!registrationView(item)?.options.some(o => o.execution.semantic_projection)
  const [extra, mark] = useState<string[]>(item.additional_status ?? [])
  const [report, edit] = useState({ source: '', version: '', position: '', value: '' })
  const compare = Object.values(report).some(v => v.length > 0)
  const missing = compare && (!start || !end || Object.values(report).some(v => !v.trim()))
  const fact = item.tables?.[item.proposal?.fact?.table]
  const fields = Object.keys(fact?.columns ?? {}).filter(c => !fact.status_fields?.includes(c))
  const alarm = item.reconciliation
  const invalid = (extended && !start) || !!start !== !!end || (!!start && start >= end)
  const path = '/learning/' + item.id
  const f = item.trial?.feedback
  const view = registrationView(item)
  const verification = item.progress?.verification
  const sameOperation = !!uncertain && uncertain.status === 'unknown' && uncertain.study === item.id &&
    uncertain.revision === item.revision + 1 && verification?.study_revision === item.revision &&
    verification.trial_after === uncertain.action
  const confirmed = view?.status === 'confirmed'
  const period = view?.period
  const trial = verification?.trial_basis === true || sameOperation
  return <SectionCard label="试算与人工选择" title="同批试算" icon={<Calculator size={18} aria-hidden />}
    subtitle={f?.period && `${periodText(f.period)} · ${item.zone}`} badge={<StatusPill>仅供核对</StatusPill>}>
    {item.inquiry && <details className="tg-details">
      <summary>本轮取证与判断依据</summary>
      {(item.inquiry.decisions || []).map((d: Data) => <p key={d.id}>{d.position} · {
        d.reason === 'verified_registration' ? '已由签认解决' :
          ({ necessary: '需要确认', deferrable: '本期可暂缓', eliminated: '已有依据', unknown: '缺少可比依据' } as Record<string, string>)[d.status] || '待核实'
      }</p>)}
      <Raw title="对照结果、有效范围与失效条件" data={item.inquiry} />
    </details>}
    {verification?.inventory && <div className="tg-gov-banner" data-tone={verification.inventory.error ? 'caution' : 'neutral'}>
      <strong><ScanSearch size={15} aria-hidden /> 材料及列位置反查</strong>
      {verification.inventory.error
        ? <p className="tg-warn">无法核对本版原件清单，请重新核实。</p>
        : <>
          <p>授权范围内共 {verification.inventory.units} 处，未获完整引证 {verification.inventory.missing} 处，
            登记与引证双方均未列出 {verification.inventory.common_omissions ?? '尚待核实'}。</p>
          <p>未列出的位置可能与任务无关。自由文本是否理解完整，仍需复核。</p>
          {!!verification.inventory.pending?.length && <Raw title="查看待复核的原文及列坐标" data={verification.inventory.pending} />}
        </>}
    </div>}
    {f && <>
      {f.as_of && <p>试算知识时点　{f.as_of}</p>}
      {item.observation?.decision?.retained?.length > 0 &&
        <p className="tg-gov-banner" data-tone="caution">仅为当前假设下的条件试算。下列事项仍未解决，不能据此做正式判断。{item.proposal.unresolved.join(' · ')}</p>}
      <div className="tg-gov-grid">
        {f.results.map((r: Data, i: number) => <article className="tg-stack tg-gov-card" key={i}>
          <strong>{levelNames[verification?.levels?.[i]] || '完整性未核定'}</strong>
          <Result result={r} name={nameOf(i, confirmed)} />
        </article>)}
        {f.prior && <article className="tg-gov-card"><Result result={f.prior} name="原发布同批复算" /></article>}
      </div>
      <Comparison feedback={f} confirmed={confirmed} />
      {alarm && <div className="tg-gov-banner" data-tone={alarm.status === 'matched' ? 'neutral' : 'caution'}>
        <strong>与现有报表核对</strong>
        <p>{item.reported?.source} · {item.reported?.version} · {item.reported?.position}　
          {item.reported?.value} {item.reported?.unit}（原值）</p>
        <p>{alarm.status === 'matched' ? '可比项原值相同，仍需独立核对口径。'
          : alarm.status === 'different' ? '发现差异，已列为调查项。' :
            alarm.status === 'incomparable' ? '期间或单位不一致，无法比较。' : '试算缺证，尚不能核对。'}</p>
        {alarm.investigations?.map((issue: Data) => <p key={issue.id}>
          {nameOf(issue.candidate, confirmed)}　试算减报表为 {issue.difference}，待调查
        </p>)}
        {!!alarm.unmeasured?.length && <p>还有 {alarm.unmeasured.length} 项未能复算。</p>}
      </div>}
      <Raw title="核对试算方法、来源和回执" data={item.trial} />
    </>}
    {view && !item.progress.trial_readonly && <>
      {item.progress.observation_allowed && view.options.length === 1 &&
        <Explore key={[item.id, item.revision, view.version].join("/")} item={item} option={view.options[0]} version={view.version} blocked={!!blocked}
          submit={body => run(() => manual(path + '/trial', body))} />}
      {trial && confirmed && period && <div className="tg-action-bar">
        <button className="btn" disabled={blocked} onClick={() => run(() =>
          manual(path + '/trial', { revision: item.revision, period: { start: period.start, end: period.end } }))}>
          按登记期间重新试算</button>
        <p>{period.start} 至 {period.end}（不含截止日） · {item.zone}</p>
      </div>}
      {trial && !confirmed && <details className="tg-details tg-gov-card" open={!f}>
        <summary>手动诊断试算</summary>
        <div className="tg-stack">
          <p>仅供核对候选。{extended ? '请指定试算期间。' : '留空取实收和应报的完整日期范围，超过 3660 天须指定期间。'}试算会更新本版记录，不能替代登记。</p>
          {extended && item.proposal?.fact?.known_at_col && <Instant label="知识时点（选填）" value={at} onChange={setAt} />}
          <div className="tg-dates">
            <Field label="试算起日"><input className="field" type="date" value={start} onChange={e => from(e.target.value)} /></Field>
            <Field label="截止日（不含）"><input className="field" type="date" value={end} onChange={e => until(e.target.value)} /></Field>
          </div>
          {invalid && <p className="tg-warn">请同时填入两端日期，截止日晚于起日。</p>}
          {!extended && <details>
            <summary>补充事实表中的状态列（已选 {extra.length} 列）</summary>
            <p>系统会核对执行条件、分组及目录中已声明的状态列。请补选目录未标出的状态列。</p>
            {fields.map(c => <label className="tg-pick" key={c}>
              <input type="checkbox" checked={extra.includes(c)} onChange={e =>
                mark(e.target.checked ? [...extra, c] : extra.filter(name => name !== c))} />{c}</label>)}
          </details>}
          <details>
            <summary>添加同期间报表对照</summary>
            <p>按本次试算期间和单位填写原值。比率请填未转成百分数的数值。报表只用于提示差异。</p>
            {([['source', '报表来源'], ['version', '报表版本'], ['position', '位置'], ['value', '报表原值 ' + (item.proposal?.unit ?? '')]] as const)
              .map(([key, label]) => <Field key={key} label={label}><input className="field"
                maxLength={key === 'value' ? 512 : 256} value={report[key]} onChange={e => edit({ ...report, [key]: e.target.value })} /></Field>)}
            {missing && <p className="tg-warn">请补全日期和报表信息，或清空报表输入。</p>}
          </details>
          <div><button className="btn" disabled={blocked || invalid || missing} onClick={() => run(() =>
            manual(path + '/trial', { revision: item.revision, period: start ? { start, end } : null,
              ...(extended ? (at && { as_of: new Date(at).toISOString() }) : { additional_status: extra }),
              ...(compare ? { reported: { ...report, unit: item.proposal.unit, period: { start, end } } } : {}) }))}>
            同批数据诊断试算</button></div>
        </div>
      </details>}
      {item.progress.can_submit === true && !blocked && !uncertain && f &&
        <Decision item={item} run={run} review={review} />}
    </>}
  </SectionCard>
}

function Decision({ item, run, review }: Pick<Props, 'item' | 'run' | 'review'>) {
  const [basis, explain] = useState('')
  const [independent, affirm] = useState(false)
  const [readers, allow] = useState<string>((item.readers || []).join(','))
  const [selected, pick] = useState(false)
  const [impact, preview] = useState<Data>()
  const [matches, match] = useState<Record<string, string>>({})
  const f = item.trial.feedback
  const previous = f.previous_fields || {}
  const types = f.results[0]?.types || {}
  const continuity = item.previous ? Object.fromEntries(Object.keys(types).map(k =>
    [k, matches[k] || null])) : undefined
  const pending = continuity && Object.keys(continuity).some(k => !Object.hasOwn(matches, k))
  const path = '/learning/' + item.id
  const decision = { revision: item.revision, basis, independent: independent && item.progress.registration.assurance_level === 'L3',
    continuity, readers: readers.split(/[,，]/).map(v => v.trim()).filter(Boolean), index: 0 }
  return <section className="tg-gov-banner" data-tone="accent" aria-label="选择解释并送审" onChange={() => preview(undefined)}>
    <h2><FileCheck2 size={18} aria-hidden /> 核对执行稿与送审</h2>
    <strong><TrustBadge label={item.trust_label} /> {item.trust_label}</strong>
    <p>本次送审对应第 {item.revision} 版、{periodText(f.period)} 的试算。提交后，业务定义与本地绑定仍需分别审核。</p>
    <p>{registrationView(item)?.options.find(o => o.id === item.progress.registration.confirmed_option)?.label}</p>
    <label className="tg-pick"><input name="learn_choice" type="checkbox" checked={selected}
      onChange={e => { pick(e.target.checked); affirm(false); match({}); explain('') }} />
      我确认送审以上登记执行条件和对应的试算结果 · {f.results[0]?.display}</label>
    {selected && <>
      {continuity && <fieldset className="tg-stack"><legend>逐项确认沿用的业务身份</legend>
        <p>仅当含义、日期或对象身份、成员编码规则延续时选择原字段。即使同名，含义改变也要选择新含义。应报名册的键按顺序一一对应。</p>
        {Object.keys(continuity).map(k => <Field key={k} label={k + ' · ' + types[k].kind}>
          <select className="field" value={Object.hasOwn(matches, k) ? matches[k] : '-'}
            onChange={e => { match({ ...matches, [k]: e.target.value }); affirm(false) }}>
            <option value="-" disabled>请确认身份</option>
            <option value="">新含义</option>
            {Object.keys(previous).map(old => <option key={old} value={old}
              disabled={matches[k] !== old && Object.values(matches).includes(old)}>{old} · {previous[old]}</option>)}
          </select></Field>)}
      </fieldset>}
      <Field label="选择依据与同批数据的确认说明"><input className="field" maxLength={180} value={basis} onChange={e => explain(e.target.value)} /></Field>
      <Field label="开放给这些用户名（逗号分隔，默认仅搭建者和管理员）"><input className="field" value={readers} onChange={e => allow(e.target.value)} /></Field>
      <label className="tg-pick"><input type="checkbox" checked={independent} disabled={pending} onChange={e => affirm(e.target.checked)} />
        我已核对业务身份、字段类型、总体和计入规则。{item.progress.registration.assurance_level === 'L2'
          ? '已核对按日控制总数，未核验逐键完整性。' : '应报清单来自独立依据，与明细属于同一批次。'}</label>
      {impact && <><p>预计保留 {impact.preserved_records} 份历史记录。变动项　{impact.changed.join('、')}</p>
        <Raw title="查看绑定与影响范围" data={impact} /></>}
      <div><button className="btn btn-primary" disabled={pending || !basis.trim() || !independent}
        onClick={() => run(async () => {
          if (!impact) preview({ ...await send<Data>(path + '/impact', decision), requestId: actionKey() })
          else review((await submitDraft(path + '/draft', decision, impact.requestId)).id)
        })}>{impact ? '送交业务与绑定审核' : '预览影响'}</button></div>
    </>}
  </section>
}
