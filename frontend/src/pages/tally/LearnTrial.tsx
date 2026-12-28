import { useState } from 'react'
import { actionKey, submitDraft, periodText, send, type Data } from './api'
import { Field, Raw, Table } from './common'

export function Types({ domains }: { domains?: Data }) {
  if (!domains) return null
  const labels: Data = { number: '精确数值', identity: '身份', text: '文本', boolean: '布尔', date: '业务日', code: '编码' }
  return <p>字段解释　{Object.entries(domains).map(([k, v]) =>
    k + '（' + v.physical + ' → ' + labels[v.kind] + '）').join('、')}</p>
}

const pairLabels: Record<string, string> = {
  same_observed: '本期相同，逻辑等价未知', different: '有差异',
  incomparable: '不可比', missing_evidence: '缺证或求值未完成',
}
const gapLabels: Record<string, string> = {
  uncovered_days: '缺应报依据的日期', missing: '应报未收', extra: '清单外实收',
  duplicates: '实收身份重复', duplicate_obligations: '应报身份重复',
}
const nameOf = (id: number | 'prior') => id === 'prior' ? '原发布' : '解释 ' + (id + 1)

function Inclusion({ state }: { state?: Data | null }) {
  if (!state) return <>待核验</>
  if (!state.population) return <>不在总体</>
  if (!state.scope) return <>不在本次范围</>
  const input = (key: string) => state[key] ? '计入 ' + (state.values?.[key] ?? '（值待核）') : '条件不符'
  return state.right === undefined ? <>{input('left')}</> :
    <>分子{input('left')}<small>分母{input('right')}</small></>
}

function Comparison({ feedback: f }: { feedback: Data }) {
  const names = f.results.map((_: Data, i: number) => nameOf(i))
  if (f.prior) names.push(nameOf('prior'))
  return <>
    {f.comparisons?.map((pair: Data, i: number) => <div key={i} className="tg-path">
      <div className="tg-line">
        <b>{nameOf(pair.a)} → {nameOf(pair.b)}</b>
        <span className="tg-pill">{pairLabels[pair.status] || '待核对'}</span>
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
  if (r.issue) return <div className="tg-note">
    <b>{name}</b>
    <p className="tg-warn">{r.issue.message}</p>
    {r.issue.proof && <p>应报 {r.issue.proof.expected} · 实收 {r.issue.proof.observed}</p>}
    {Object.entries(gapLabels).map(([key, label]) => r.issue.proof?.differences?.[key] > 0 &&
      <p key={key}>{label}　{r.issue.proof.differences[key]}
        {r.issue.examples?.[key]?.length > 0 && <span>　样件　{r.issue.examples[key].map(
          (v: string | string[]) => Array.isArray(v) ? v.join(' · ') : v).join('，')}</span>}</p>)}
    <Raw title="核对失败原因与待补材料" data={r.issue} />
  </div>
  return <div className="tg-note">
    <div className="tg-line"><b>{name}　{r.display}</b>
      <span>{r.inputs.left.value}{r.inputs.right && ' ÷ ' + r.inputs.right.value}</span></div>
    <p>应报 {r.proof.expected} · 实收 {r.proof.observed} · 实际计入 {r.proof.qualified.left}
      {r.inputs.right && ' / ' + r.proof.qualified.right} 条</p>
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

export function LearnTrial({ item, run, manual, review, blocked, uncertain }: Props) {
  const [start, from] = useState(''), [end, until] = useState('')
  const path = '/learning/' + item.id
  const f = item.trial?.feedback
  // Only the Host grants eligibility. A partial or contradictory response cannot enable controls.
  const verification = item.progress?.verification
  // "blocked" also covers a missing or stale confirmation of the current unknown action.
  const sameOperation = !!uncertain && uncertain.status === 'unknown' && uncertain.study === item.id &&
    uncertain.revision === item.revision + 1 && verification?.study_revision === item.revision &&
    verification.trial_after === uncertain.action && verification.revoked?.length === 0
  const canSubmit = item.progress?.can_submit === true && item.progress.status === 'review' &&
    !item.progress.open?.length && !item.progress.conflicts?.length && !item.question &&
    !item.proposal.question && item.proposal.unresolved?.length === 0 && item.proposal.variants?.length === 1 &&
    (verification == null || (verification.submit === true && verification.study_revision === item.revision &&
      verification.gaps?.length === 0 && verification.revoked?.length === 0))
  const sources: Data[] = Object.values(item.trial?.vector || {})
  const fixed = sources.length > 0 && sources.every(v => v.snapshot && v.sha)
  const invalid = !!start !== !!end || (!!start && start >= end)
  return <section className="tg-path tg-stack" aria-label="试算与人工选择">
    <div className="tg-line">
      <h2>同批试算</h2>
      {f?.period && <span>{periodText(f.period)} · {item.zone}</span>}
      <span className="tg-pill">仅供核对</span>
    </div>
    {f && <>
      {f.results.map((r: Data, i: number) => <Result key={i} result={r} name={nameOf(i)} />)}
      {f.prior && <Result result={f.prior} name="原发布同批复算" />}
      <Comparison feedback={f} />
      <Raw title="核对试算方法、来源和回执" data={item.trial} />
    </>}
    {item.progress?.trial_readonly ? <p className="tg-warn">原学习版本仅可复看。补充依据并重新学习后可核对新修订。</p> :
      item.proposal.roster ? <details className="tg-details" open={!f}>
      <summary>手动核对指定期间</summary>
      <div className="tg-stack">
        <p>留空时取实收和应报记录的完整日期范围。跨度超过 3660 天时须指定期间。核对会更新本任务的试算记录，保留待决项。</p>
        <div className="tg-dates">
          <Field label="试算起日"><input className="field" type="date" value={start} onChange={e => from(e.target.value)} /></Field>
          <Field label="截止日（不含）"><input className="field" type="date" value={end} onChange={e => until(e.target.value)} /></Field>
        </div>
        {invalid && <p className="tg-warn">请同时填入两端日期，截止日晚于起日。</p>}
        <div><button className="btn" disabled={blocked || invalid || (verification?.trial_basis === false && !sameOperation)} onClick={() => run(() =>
          manual(path + '/trial', { revision: item.revision, period: start ? { start, end } : null }))}>
          同批数据试算全部解释</button></div>
      </div>
    </details> : <p className="tg-warn">须先取得独立应报清单，才能核对覆盖范围。</p>}
    {f && !item.progress?.trial_readonly && !blocked && !uncertain && (!canSubmit ? <p className="tg-warn">仍有待处理的问题。请按上方进度继续学习，手动试算不会解除限制。</p> :
      !fixed ? <p className="tg-warn">送审前请使用可固定版本的只读来源。</p> :
      f.results.length === 1 && !f.results[0].issue && f.results[0].value != null && f.results[0].proof?.complete === true &&
        <Decision item={item} run={run} review={review} />)}
  </section>
}

function Decision({ item, run, review }: Pick<Props, 'item' | 'run' | 'review'>) {
  const [basis, explain] = useState('')
  const [independent, affirm] = useState(false)
  const [readers, allow] = useState<string>((item.readers || []).join(','))
  const [index, pick] = useState(-1)
  const [impact, preview] = useState<Data>()
  const [matches, match] = useState<Record<string, string>>({})
  const f = item.trial.feedback
  const previous = f.previous_fields || {}
  const types = f.results[index]?.types || {}
  const continuity = item.previous ? Object.fromEntries(Object.keys(types).map(k =>
    [k, matches[k] || null])) : undefined
  const pending = continuity && Object.keys(continuity).some(k => !Object.hasOwn(matches, k))
  const path = '/learning/' + item.id
  const decision = { revision: item.revision, basis, independent, continuity, readers: readers.split(/[,，]/).map(v => v.trim()).filter(Boolean), index }
  return <section className="tg-path tg-stack" aria-label="选择解释并送审" onChange={() => preview(undefined)}>
    <h2>人工选择与送审</h2>
    <p>依据第 {item.revision} 版、{periodText(f.period)} 的试算选择解释。提交后，业务定义与本地绑定仍需分别审核。</p>
    <fieldset className="tg-toggles"><legend>选择已完成核验的解释</legend>
      {f.results.map((r: Data, i: number) => r.value != null && r.proof?.complete &&
        <label key={i}><input name="learn_choice" type="radio" checked={i === index}
          onChange={() => { pick(i); affirm(false); match({}); explain('') }} />
          {nameOf(i)} · {item.proposal.variants[i].meaning} · {r.display}</label>)}
    </fieldset>
    {index >= 0 && <>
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
        我已核对业务身份及成员等价关系、字段类型及转换、总体与各项计入规则、业务日期与范围。应报清单来自独立依据，与明细属于同一批次。</label>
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
