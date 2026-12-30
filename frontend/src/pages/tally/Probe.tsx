import { useState } from 'react'
import { FileSearch, ShieldCheck } from 'lucide-react'
import { assessments, read, send, useJob, useRemote, type Data } from './api'
import { ErrorLine, Field, Raw } from './common'
import { ModelChoice, scopeText } from './Learn'
import type { Sources } from './Sources'
import { SectionCard, StatusPill, type PillTone } from './ui/primitives'

const implications: Record<string, string> = {
  lead: '模型线索，未确认', association: '相关现象', necessary: '假设成立必须如此',
  sufficient: '该预测成立足以支持此假设', equivalent: '必要且充分',
}
const expectation = (v: string) => v === 'yes' ? '预期存在' : v === 'no' ? '预期缺席' : '无明确预测'

const sections = { observation: '原证据与观察', decision: '原调查方法与裁决', sequence: '选择、排序、执行与停止' }
const statusText: Record<string, string> = {
  verified: '已核对', limited: '复核受限', unavailable: '不可复核', not_applicable: '不适用',
}
const verdictTones: Record<string, PillTone> = { supported: 'good', contradicted: 'danger', conflict: 'caution' }
const stops: Record<string, string> = {
  step_limit: '已达本轮检查上限', no_eligible: '余项对当前解释没有可用预测',
  completed: '已查完全部候选', empty_plan: '本轮没有候选检查',
}
const roundId = (state?: Data) => state?.id || state?.archive_id

function Verification({ result }: { result: Data }) {
  const complete = result.verified && Object.keys(sections).every(key => result.levels?.[key]?.status === 'verified')
  return <div className="tg-ops-notice" data-tone={complete ? 'good' : 'caution'} role="status">
    <strong>{complete ? '三层复核一致' : '复核范围有限'} · 累计记录 {result.count} 项观察</strong>
    <div className="tg-ops-fields">
      {Object.entries(sections).map(([key, title]) => {
        const level = result.levels?.[key]
        return <div className="tg-ops-item" key={key}>
          <div className="tg-line"><b>{title}</b>
            <StatusPill tone={level?.status === 'verified' ? 'good' : 'caution'}>
              {statusText[level?.status] || '状态未知'}</StatusPill></div>
          <p>{level?.reason || '未返回该层复核依据。'}</p>
        </div>
      })}
    </div>
    <p>复核不会重新调用模型。模型建议的业务含义仍需人工判断。</p>
  </div>
}

export function Probe({ uid, enabled }: {uid: string; enabled: boolean}) {
  const path = '/records/' + uid + '/probe'
  const [local, save] = useState<Data>()
  const current = useRemote<Data>(path)
  const state = local || current.data
  const job = useJob()
  const [materials, notes] = useState(''), [lineage, origin] = useState('')
  const [exhaustive, setExhaustive] = useState(false)
  const [consent, choose] = useState<Data>({})
  const [selected, select] = useState('')
  const [checked, mark] = useState<Data>()
  const atLimit = state?.sources?.at(-1)?.trace?.stop?.round_limit
  const canProbe = enabled && !state?.read_only && !atLimit && !!state?.focus.subject
  const models = useRemote<Data>(canProbe ? '/models' : null)
  const sources = useRemote<Sources>(canProbe ? '/sources' : null)
  const tables = sources.data?.sources.filter(s => s.snapshot).flatMap(s => Object.keys(s.tables).map(table =>
    ({ name: s.name, table, source_id: s.id, id: s.id + '/' + table }))) || []
  const table = tables.find(t => t.id === selected)
  const [plan, preview] = useState<Data>()
  const [links, link] = useState<string[][]>([])
  const [basis, explain] = useState('')
  const [continuity, identify] = useState<string[]>([])
  const latestId = roundId(state)
  const verify = () => job.run(async () => {
    mark(undefined)
    const result = await read<Data>(path + '/verify')
    const fresh = await read<Data>(path)
    save(fresh)
    if (roundId(fresh) !== latestId || fresh.read_only) preview(undefined)
    if (roundId(fresh) !== result.id || fresh.read_only && result.verified) {
      throw new Error('复核期间调查或可用方法已更新，请重新复核。')
    }
    mark(result)
  })
  const reviewed = links.some(row => row.some(role => role !== 'lead'))
  const submit = () => job.run(async () => {
    if (!table) return
    mark(undefined)
    const request = { materials, lineage, exhaustive, consent, previous: state?.id,
      source: { table: table.table, source_id: table.source_id } }
    if (!plan) {
      const result = await send<Data>(path, { ...request, preview: true })
      preview(result)
      identify(result.tests.map(() => Object.keys(result.propositions).length ? "" : "new"))
      link(result.tests.map(() => result.hypotheses.map(() => 'lead')))
      explain('')
      return
    }
    save(await send<Data>(path, { ...request, proposal: plan.proposal, ...(reviewed ? { links, basis, continuity: continuity.map(k => k === "new" ? null : k) } : {}) }))
    preview(undefined)
    notes(''); origin(''); setExhaustive(false); choose({}); select('')
  })
  return <SectionCard className="tg-ops" title="用独立材料核查竞争解释" icon={<FileSearch size={18} aria-hidden />}
    badge={state?.read_only && <StatusPill>只读原件</StatusPill>}
    actions={latestId && <button type="button" className="btn" disabled={job.busy} onClick={verify}>
      <ShieldCheck size={15} aria-hidden />复核取证</button>}>
    {!state && !current.error && <p role="status">正在读取取证材料…</p>}
    {checked && checked.id === latestId && <Verification result={checked} />}
    <ErrorLine message={current.error || job.error || models.error || sources.error} />
    {state && <>
      <div className="tg-ops-notice">
        {state.focus.axis && <strong>{state.focus.axis} · {state.focus.member || state.focus.members?.join('、')}
          {state.focus.subject && <>　{state.focus.keys.join('、')} = {state.focus.subject.join('、')}</>}</strong>}
        {state.focus.components && <p>分区净贡献 {state.focus.net} {state.focus.unit}　
          {Object.entries(state.focus.components).map(([key,v]) => ({
            stable: '可比对象', normalization: '总体分母', roster: '应报构成', population: '总体资格',
            scope: '查询范围', eligibility: '输入资格', membership: '成员归属', mixed: '无法逐一对齐',
          } as Data)[key] + ' ' + v).join('，')}</p>}
        {state.archive && <Raw title="旧版调查原件" data={state.archive} />}
        <p>{state.focus.limit}</p>
      </div>
      {state.replay_limit && <p className="tg-warn">{state.replay_limit}</p>}
      {state.method_manifest?.fingerprint && <p>当时登记的调查方法 {state.method_manifest.edition} · 指纹 {state.method_manifest.fingerprint.slice(0, 12)}</p>}
      {state.sources?.map((source: Data, i: number) => {
        const trace = source.trace
        if (!trace?.order || !trace.unexecuted || !trace.stop || !trace.budget) return null
        const questions = (indices: number[]) => indices.map(j =>
          `第 ${j+1} 项「${source.plan?.tests?.[j]?.question || '候选缺失'}」`).join(' → ') || '无'
        return <div className="tg-ops-item" key={i}>
          <div className="tg-line">
            <StatusPill tone="accent">第 {i+1} 轮</StatusPill>
            <b>已查 {trace.order.length} 项，上限 {trace.budget.steps} 项</b>
            <span>{stops[trace.stop.reason]}</span>
          </div>
          <p>执行顺序　{questions(trace.order)}</p>
          <p>未执行　{questions(trace.unexecuted)}</p>
        </div>
      })}
      {atLimit && <p className="tg-ops-notice" data-tone="caution">已达本次调查轮数上限，保留尚未解决的解释。</p>}
      {state.verdict?.length > 0 && <p>{state.read_only ? '原件中的历史裁决' : '以下判断'}只针对模型提出的预测。请展开核对原话、实际检查条件及预期。即使记录吻合，也无法证明预测本身成立。</p>}
      {state.verdict?.length > 0 && <div className="tg-ops-fields">
        {state.verdict.map((v: Data) => <article className="tg-ops-item" key={v.text}>
          <div className="tg-line">
            <StatusPill tone={verdictTones[v.status]}>{assessments[v.status]}</StatusPill><strong>{v.text}</strong>
          </div>
          <p>已核必要条件 {v.checked_necessary} · 待核 {v.pending} · 命题冲突 {v.conflicts?.length || 0} · 线索 {v.leads.filter((l: Data) => l.expected !== 'unknown').length}</p>
        </article>)}
      </div>}
      {state.history?.map((h: Data, i: number) => <details key={i} className="tg-details tg-ops-disclosure tg-probe-history">
        <summary>{i+1}　模型提议「{h.probe.question}」 · 实际原子条件
          <StatusPill tone={h.finding === 'unknown' ? 'caution' : 'neutral'}>
            {h.finding === 'yes' ? '匹配' : h.finding === 'no' ? '确认缺席' : '证据不足'}</StatusPill>
        </summary>
        {h.approval && h.links.some((role: string) => ['necessary', 'sufficient', 'equivalent'].includes(role)) && <p>命题 {h.test_id.slice(0, 6)} · {state.propositions[h.test_id]}　观察 {h.observation.slice(0, 6)}</p>}
        <p>选择时纳入的解释　{h.live_before.join('、')} · 对立预测 {h.contrasts} 对</p>
        {h.selection?.reset && <p>上一轮所有解释均有反证，本轮首项重新比较全部解释。</p>}
        {h.approval && <p>本轮确认依据　{state.sources[h.round-1].basis}</p>}
        <p>依据　「{h.probe.quote}」</p>
        <p>第 {h.round} 轮　{state.sources[h.round-1].lineage} · {state.sources[h.round-1].table}　
          以 {h.probe.relation.keys.join('、')} 对应对象，按 {h.probe.relation.day} 归期，检查是否有记录满足 {scopeText([[h.probe.condition]])}</p>
        <ul>{h.probe.expect.map((v: string, j: number) => <li key={j}>
          {state.hypotheses[j]}　{expectation(v)} · {implications[h.links[j]]}　
          {h.before && <>{assessments[h.before[j]]} → </>}{assessments[h.after[j]]}
        </li>)}</ul>
        <p>核查 {h.checked} 条，匹配 {h.matched} 条。{h.limit}</p>
      </details>)}
      {state.next && <p>待核实的补查建议　{state.next}</p>}
      {state.limit && <p className="tg-warn">{state.limit}</p>}
      {state.id && <Raw title="按轮次查看方法、预测、裁决和来源回执" data={{
        id: state.id,
        status: state.status,
        hypotheses: state.hypotheses,
        propositions: state.propositions,
        verdict: state.verdict,
        next: state.next,
        limit: state.limit,
        history: state.history?.map((h: Data) => ({
          round: h.round,
          test_id: h.test_id,
          finding: h.finding,
          checked: h.checked,
          matched: h.matched,
          limit: h.limit,
          live_before: h.live_before,
          contrasts: h.contrasts,
          links: h.links,
          before: h.before,
          after: h.after,
          probe: h.probe && { question: h.probe.question, quote: h.probe.quote, expect: h.probe.expect, relation: h.probe.relation },
        })),
      }} />}
      {canProbe && <>
        <fieldset className="tg-stack tg-ops-group" disabled={!!plan || job.busy}>
          <legend>独立取证材料</legend>
          <div className="tg-dates">
            <Field label="新增已授权的独立取证表"><select className="field" value={selected} onChange={e => select(e.target.value)}>
              <option value="">选择版本化来源</option>
              {tables.map(t => <option key={t.id} value={t.id}>{t.name} · {t.table}</option>)}
            </select></Field>
            <Field label="原始出处（同源副本填写同一出处）"><input className="field" maxLength={180} value={lineage}
              onChange={e => origin(e.target.value)} /></Field>
          </div>
          <Field label="说明资料记录的含义、对应对象和日期，以及掌握的业务经验">
            <textarea className="field" rows={4} maxLength={6000} value={materials} onChange={e => notes(e.target.value)} /></Field>
          <label className="tg-pick"><input type="checkbox" checked={exhaustive} onChange={e => setExhaustive(e.target.checked)} />
            已独立确认该来源完整覆盖本期该对象，可用未出现的记录判断缺席</label>
          <ModelChoice providers={models.data?.providers || []} value={consent} change={choose} />
        </fieldset>
        {plan && <>
          <p className="tg-ops-notice" data-tone="caution">尚未读取取证记录。默认按线索核查，引用不等于推论成立。仅在有业务依据时确认预测和假设的关系。</p>
          {plan.tests.map((t: Data, i: number) => <div className="tg-ops-item" key={i}>
            <p>模型提议「{t.question}」　引用「{t.quote}」</p>
            <p>仅核实本期是否存在以下记录。按 {t.relation.keys.join('、')} 对应对象，{t.relation.day} 归期，检查 {scopeText([[t.condition]])}</p>
            {reviewed && <Field label="确认观察的业务命题。仅在对象、期间、含义和肯定方向均相同时沿用">
              <select className="field" value={continuity[i]} disabled={job.busy}
                onChange={e => identify(continuity.map((k, j) => i === j ? e.target.value : k))}>
                <option value="">请选择</option><option value="new">不同命题，单独核验</option>
                {Object.entries(plan.propositions).map(([id, q]) =>
                  <option key={id} value={id}>沿用 {id.slice(0, 6)} · {String(q)}</option>)}
                {plan.tests.slice(0, i).map((v: Data, j: number) =>
                  <option key={j} value={'@' + j}>同本轮第 {j+1} 项 · {v.question}</option>)}
              </select>
            </Field>}
            {plan.hypotheses.map((h: string, j: number) => <Field key={j} label={h + ' · ' + expectation(t.expect[j])}>
              <select className="field" value={links[i][j]} disabled={job.busy || t.expect[j] === 'unknown'}
                onChange={e => link(links.map((row, a) => row.map((v,b) => a === i && b === j ? e.target.value : v)))}>
                {Object.entries(implications).map(([k,v]) => <option key={k} value={k}>{v}</option>)}
              </select>
            </Field>)}
          </div>)}
          <p>模型拟议的取证方向，未经核实　{plan.need}</p>
          {reviewed && <Field label="我确认上述关系及对应范围，业务依据为"><textarea className="field" value={basis}
            onChange={e => explain(e.target.value)} maxLength={600} /></Field>}
        </>}
        <div className="tg-action-bar">
          {plan && <button type="button" className="btn" disabled={job.busy} onClick={() => preview(undefined)}>返回修改材料</button>}
          <button type="button" className="btn btn-primary" disabled={!table || job.busy || !consent.approved || !lineage
            || materials.length < 5 || (plan && reviewed && (!basis.trim() || continuity.some(k => !k)))}
            onClick={submit}>{job.busy ? '处理中…' : !plan ? '推导预测' : reviewed ? '按已确认的推论核查' : '仅核查探索性线索'}</button>
        </div>
      </>}
    </>}
  </SectionCard>
}
