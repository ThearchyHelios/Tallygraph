import { Probe } from './Probe'
import { TemporalRecord, TrustBadge } from './Temporal'
import { SemanticQuestion } from './Ask'
import { Fragment, useId, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Bell, CheckCircle2, ChevronRight, FileCheck2, FileSearch, GitBranch, ListRestart, RotateCcw, ShieldCheck, Undo2 } from 'lucide-react'
import { actionKey, change, fmt, metric, operations, refKinds, send, short, stamp, tiers, useJob,
  type Data, type Options, type Result } from './api'
import { ClaimLimits } from './DiscoveryEvidence'
import { Definition, ErrorLine, Field, PlanView, Raw, Table } from './common'
import { Summary, StateTable, Views } from './Views'
import { Inquiry, InvestigationResult, type Done } from './Inquiry'
import { Correction, Issue, Report } from './Report'
import { RegisterWatch } from './Watch'
import { SaveWorkflow } from './Workflow'
import { AuditDrawer, StatusPill } from './ui/primitives'

function Followup({ result, onDone }: { result: Result; onDone: Done }) {
  const { release: r, analysis: a } = result
  const [groups, setGroups] = useState(a!.options.groups)
  const [reference, setReference] = useState('keep')
  const [players, setPlayers] = useState<Options['players']>(a!.options.players)
  const [plan, setPlan] = useState<Data>()
  const [key, setKey] = useState('')
  const job = useJob()
  const changed = JSON.stringify(groups) !== JSON.stringify(a!.options.groups)
  const comparing = reference === 'keep' && a!.comparison?.kind === 'actual'
  const options: Options = { ...a!.options, players, groups, operations: [], preferred: [] }
  if (comparing) {
    if (r.ratio && groups.length) options.operations.push('C06')
    if (r.additive && groups.length) options.operations.push('C05')
    if (r.formula) options.operations.push('C07')
    if (groups.length > 1 && (r.ratio || r.additive)) options.operations.push('C08')
  }
  const submit = () => job.run(async () => {
    if (changed) {
      const end = '/records/' + result.id + '/supplement'
      if (!plan) {
        setPlan(await send<Data>(end + '/plan', options))
        setKey(actionKey())
      } else onDone(await send<Result>(end, { options, key, plan_id: plan.plan_id }))
    } else {
      const approved = reference === 'keep' ? null : { kind: r.references[reference].kind, approved_id: reference }
      onDone(await send<Result>('/reanalyze', { key: actionKey(), request: { anchor: result.id, options, approved } }))
    }
  })
  return <details className="tg-panel tg-details">
    <summary><ListRestart size={15} aria-hidden /> 沿用原观测分析</summary>
    <form className="tg-stack" aria-label="沿用原始观测" method="post" action="/api/tally/reanalyze"
      onChange={() => { setPlan(undefined); job.clear() }} onSubmit={e => { e.preventDefault(); void submit() }}>
      <div className="tg-dates">
        <Field label="比较参照"><select name="reference" className="field" value={reference} disabled={changed}
          onChange={e => setReference(e.target.value)}><option value="keep">沿用原参照</option>
          {Object.entries(r.references).map(([k, v]) => <option key={k} value={k}>{refKinds[v.kind]} · {v.label}</option>)}
        </select></Field>
        {r.formula && comparing && <Field label="公式层级"><select className="field" name="players" value={players}
          onChange={e => setPlayers(e.target.value as Options['players'])}>
          <option value="direct">直接因子</option><option value="underlying">底层基础量</option>
        </select></Field>}
      </div>
      {reference === 'keep' && !r.scalar && <fieldset className="tg-toggles">
        <legend>保留原业务期和范围，调整分组</legend>
        {Object.entries(r.dimensions).map(([k, v]) => <label key={k}>
          <input name="group" type="checkbox" checked={groups.includes(k)}
            onChange={e => setGroups(e.target.checked ? [...groups, k] : groups.filter(x => x !== k))} />{v.label}
        </label>)}
      </fieldset>}
      <p>{changed ? '申请同版补证。仅能读取原数据快照，重新核对原始基础量。' : '复用已封存的观测，不重新查询业务源。'}</p>
      {plan && <PlanView plan={plan as any} />}
      <ErrorLine message={job.error} />
      <div><button className="btn btn-primary" type="submit" disabled={job.busy || plan && plan.status !== 'ready'}>
        {changed ? plan ? '确认同版补证' : '预览补证计划' : '从原件重新分析'}
      </button></div>
    </form>
  </details>
}

function Retained({ result, onDone }: { result: Result; onDone: Done }) {
  const job = useJob()
  const [key] = useState(actionKey)
  const { remaining } = result.validity!
  const options = result.analysis!.options
  const single = !remaining.includes('C04')
  const current = result.release.active && !result.release.paused
  return <div className="tg-note">
    <b>以下为更正前的原件。仍可使用的部分为{remaining.map(op => operations[op]).join('、')}。</b>
    {current && remaining.includes('C01') && <div>
      <button className="tg-link" type="button" disabled={job.busy} onClick={() => void job.run(async () => {
        const request = { anchor: result.id, single, options: { ...options,
          operations: remaining.filter(op => !['C01', 'C02', 'C04'].includes(op)),
          preferred: [], groups: remaining.includes('C02') ? options.groups : [] } }
        onDone(await send<Result>('/reanalyze', { request, key }))
      })}>仅用有效项生成新结果</button>
    </div>}
    <ErrorLine message={job.error} />
  </div>
}

function VersionResult({ result }: { result: Result }) {
  const v = result.version_analysis!
  const rows = { '00': '旧规则 × 旧输入', '01': '旧规则 × 新输入', '10': '新规则 × 旧输入', '11': '新规则 × 新输入' }
  return <section className="tg-panel tg-stack">
    <h3>{v.mode === 'ordered' ? '三格顺序法' : v.mode === 'restate' ? '按新规则统一重述' : '四格对称法'}</h3>
    {v.mode === 'restate' ? <p>重述变化 <b>{change(v.restated, v.unit)}</b></p> :
      <div className="tg-summary">
        <div><span>原报差额</span><strong>{change(v.delta, v.unit)}</strong></div>
        <div><span>输入变化</span><strong>{change(v.inputs, v.unit)}</strong></div>
        <div><span>规则影响</span><strong>{change(v.rules, v.unit)}</strong></div>
      </div>}
    <Table title="交叉求值" headers={['求值坐标', '业务期', '原始值', '输入观测']}>
      {Object.entries(rows).map(([k, label]) => v.cells[k] && <tr key={k}>
        <th scope="row">{label}</th><td>{v.cells[k].window.start}</td><td>{metric(v.cells[k].value, result.release)}</td>
        <td><Link className="tg-link" to={'/tally/records/' + v.cells[k].input}>{short(v.cells[k].input)}</Link></td>
      </tr>)}
    </Table>
  </section>
}

const reviewLabels: Record<string, string> = {
  identity: '原件身份', source_coordinates: '查询坐标', values: '原始数值', coverage: '数据覆盖',
  operations: '操作条件', claims: '声明依据', limits: '结论边界', issuance: '出具等级', points: '点集',
  hypothesis: '假设', support: '支持证据', contradict: '反证', exposure: '实际暴露', inputs: '输入',
  rules: '两端规则', common_domain: '共同域', sources: '原始依据',
}

const levelLabels = {
  text: '原话可读', intent: '自然语言意图重建', request: '确认的结构化请求',
  plan: '执行计划', analysis: '结果及声明', issuance: '出具等级及依据',
}
const levelStatus = {
  verified: '已核验', limited: '受限', unavailable: '无法核验', not_applicable: '不适用',
}
type Level = { status: keyof typeof levelStatus; reason: string }
type Verification = {
  id: string; verified: boolean; scope: string; edition: string; checks?: string[]
  levels?: Partial<Record<keyof typeof levelLabels, Level>>
}

function reviewScope(scope: string, kind: string) {
  if (scope === 'fixed_projection') return '已核对报告与原始声明的对应关系'
  if (scope === 'points_and_methods') return '已核对报告引用的原件与计算方法'
  if (kind === 'observation') return '已核对观测的查询坐标、原始数值和覆盖范围'
  return '已核对保留的原始材料及计算结果'
}

function Review({ checked, result }: { checked: Verification; result: Result }) {
  if (checked.id !== result.id || checked.verified !== true) {
    return <p role="alert" className="tg-note">未能确认这份原件的核验结果。</p>
  }
  return <div role="status" className="tg-stack tg-verification">
    {result.analysis ? <>
      <div className="tg-line">
        <StatusPill tone="good" icon={<CheckCircle2 size={14} aria-hidden />}>原件回放核验通过</StatusPill>
        <span className="tg-meta">{checked.edition} · 未重新查询业务源</span>
      </div>
      <details className="tg-details"><summary>分项核验结果</summary>
        <dl className="tg-grid-list">
          {(Object.keys(levelLabels) as (keyof typeof levelLabels)[]).map(key => {
            const level = checked.levels?.[key]
            const status = level?.status
            return <Fragment key={key}>
              <dt>{levelLabels[key]}</dt>
              <dd>{status && levelStatus[status] && level?.reason
                ? <><strong className={status === 'verified' ? 'tg-positive' : status === 'not_applicable' ? '' : 'tg-warn'}>
                  {levelStatus[status]}</strong>　{level.reason}</>
                : '未返回该项核验结果'}</dd>
            </Fragment>
          })}
        </dl>
      </details>
    </> : <p className="tg-positive"><CheckCircle2 size={14} aria-hidden /> {reviewScope(checked.scope, result.kind)}
      {' '}{checked.edition}。未重新查询业务源。</p>}
    {!!checked.checks?.length && <p className="tg-meta">{checked.checks.map(k => reviewLabels[k] || k).join(' · ')}</p>}
  </div>
}

function AuditEvidence({ result }: { result: Result }) {
  const r = result.release
  return <AuditDrawer title="原件与审计证据" subtitle={r.name + ' · v' + r.version}>
    <AuditContents result={result} />
  </AuditDrawer>
}

function publicReceipt(receipt: Data) {
  return {
    execution_id: receipt.execution_id,
    query_id: receipt.query_id,
    query: receipt.query,
    attempt: receipt.attempt,
    node: receipt.node,
    started: receipt.started,
    ended: receipt.ended,
    elapsed_ms: receipt.elapsed_ms,
    row_count: receipt.row_count,
    truncated: receipt.truncated,
    snapshot: receipt.snapshot,
    statement_hash: receipt.statement_hash,
    compiled_hash: receipt.compiled_hash,
    content: receipt.content,
  }
}

function publicClaim(claim: Data) {
  return { id: claim.id, kind: claim.kind, method: claim.method, status: claim.status, limit: claim.limit }
}

function publicViewSummary(views: Record<string, Data>) {
  return Object.fromEntries(Object.entries(views).map(([op, view]) => [op, {
    method: view?.method,
    unit: view?.unit,
    groups: view?.groups,
    players: view?.players,
    components: view?.components,
    total: view?.total,
    totals: view?.totals,
    positive: view?.positive,
    negative: view?.negative,
    offset: view?.offset,
    unassigned: view?.unassigned,
    numeric_error: view?.numeric_error,
    complete: view?.complete,
    visited: view?.visited,
    unsupported: view?.unsupported,
    cutoff_ties: view?.cutoff_ties,
  }]))
}

function AuditContents({ result }: { result: Result }) {
  const r = result.release
  const points = Object.values(result.observations)
  return <>
    <Definition release={r} />
    <dl className="tg-grid-list">
      <dt>分析记录</dt><dd><code>{result.id}</code></dd>
      <dt>动作</dt><dd><code>{result.action_id}</code></dd>
      <dt>内容校验</dt><dd><code>{result.fingerprint}</code></dd>
      <dt>留存至</dt><dd>{stamp(result.expires_at)}</dd>
      <dt>模型修订</dt><dd><code>{r.model_revision}</code></dd>
      <dt>绑定修订</dt><dd><code>{r.binding_revision}</code></dd>
      {result.replay?.fingerprint && <><dt>复核方法</dt><dd>{result.replay.edition} <code>{result.replay.fingerprint}</code></dd></>}
    </dl>
    {result.replay?.manifest && <Raw title="计算方法与依赖版本" data={result.replay.manifest} />}
    {result.run_id && <Link className="tg-link" to={'/runs/' + result.run_id}>打开工作流运行</Link>}
    {points.map(pt => <div className="tg-path" key={pt.id}>
      <div className="tg-line"><b>{pt.window.start} · {pt.window.zone}</b>
        <span className="tg-meta">{pt.receipts.length} 份查询回执</span>
        <Link className="tg-link" to={'/tally/records/' + pt.id}>观测 {short(pt.id)} <ChevronRight size={13} aria-hidden /></Link>
      </div>
      <Raw title="执行坐标、期间覆盖与查询回执" data={{
        coordinate: pt.coordinate,
        coverage: pt.coverage,
        fingerprint: pt.fingerprint,
        receipts: pt.receipts.map(publicReceipt),
      }} />
    </div>)}
    {result.analysis && <>
      <Raw title="声明及其适用范围" data={result.analysis.claims.map(publicClaim)} />
      <Raw title="核对方法、原始分量与引用" data={publicViewSummary(result.analysis.views)} />
    </>}
    {result.plan && <PlanView plan={result.plan} />}
  </>
}

function NextSteps({ result, enabled, builder, onDone, onRefresh }: {
  result: Result; enabled: boolean; builder: boolean; onDone: Done; onRefresh: () => void
}) {
  const id = useId()
  const [active, setActive] = useState<string>()
  const [visited, setVisited] = useState<string[]>([])
  if (!result.owned) return null
  const r = result.release, analysis = !!result.analysis
  const raw = result.kind === 'observation'
  const actions = [
    { label: '沿用原观测', Icon: ListRestart, show: enabled && analysis, content: <Followup result={result} onDone={onDone} /> },
    { label: '单点调查', Icon: FileSearch, show: enabled && (raw || analysis) && r.uses.includes('investigation')
        && r.operations.includes('C09') && Object.keys(r.hypotheses ?? {}).length > 0,
      content: <Inquiry result={result} onDone={onDone} /> },
    { label: '出具报告', Icon: FileCheck2, show: enabled && !raw && !result.report && r.uses.includes('report'),
      content: <Issue result={result} onDone={onDone} /> },
    { label: '创建监控', Icon: Bell, show: enabled && analysis && r.uses.includes('monitor'),
      content: <RegisterWatch result={result} /> },
    { label: '保存工作流', Icon: GitBranch, show: builder && enabled && analysis && r.uses.includes('workflow'),
      content: <SaveWorkflow result={result} /> },
    { label: '更正或撤回', Icon: Undo2,
      show: !result.notices.some(n => n.record_id === result.id && n.kind !== 'reviewed' && !n.details.operations?.length),
      content: <Correction result={result} refresh={onRefresh} /> },
  ].filter(action => action.show)
  if (!actions.length) return null
  return <section className="tg-next-steps">
    <div className="tg-action-bar" role="group" aria-label="下一步">
      <strong>下一步</strong>
      {actions.map(({ label, Icon }, index) => <button key={label} type="button" className="tg-chip"
        aria-expanded={active === label} aria-controls={id + index} onClick={() => {
          if (!visited.includes(label)) setVisited([...visited, label])
          setActive(active === label ? undefined : label)
        }}>
        <Icon size={14} aria-hidden />{label}
      </button>)}
    </div>
    {actions.map(({ label, content }, index) => <div key={label} id={id + index} hidden={active !== label}
      className="tg-action-tool" ref={container => {
        // These tools load data on native toggle. Retain mounted forms so switching preserves drafts.
        const panel = container?.querySelector('details')
        if (panel && panel.open !== (active === label)) panel.open = active === label
      }}>
      {visited.includes(label) && content}
    </div>)}
  </section>
}

export function ResultView({ result, builder, onDone, onRefresh, askRefresh }: {
  result: Result; builder: boolean; onDone: Done; onRefresh: () => void; askRefresh?: number
}) {
  const verify = useJob()
  const [checked, setChecked] = useState<Verification>()
  if (result.kind === 'analysis_v2' || result.version_analysis?.method?.startsWith('bitemporal.'))
    return <TemporalRecord result={result} />
  const r = result.release
  const points = Object.values(result.observations)
  const enabled = r.active && !r.paused && !result.notices.some(n => n.kind !== 'reviewed')
  const raw = result.kind === 'observation'
  return <div className="tg-stack">
    <section className="tg-section-card tg-result-header" aria-label="结果概览">
      <header className="tg-result-heading">
        <div>
          <div className="tg-meta">{r.basis} · v{r.version} · <time dateTime={result.created_at}>{stamp(result.created_at)}</time></div>
          <div className="tg-line">
            <h2>{r.name}</h2>
            <TrustBadge label={result.trust_label ?? r.trust_label} />
            {result.tier && <StatusPill tone={result.tier === 'formal' ? 'good' : 'caution'}>
              {result.tier === 'formal' ? '正式出具' : tiers[result.tier]}
            </StatusPill>}
          </div>
        </div>
        <div className="tg-actions">
          {result.analysis && <Link className="btn btn-xs btn-ghost" to={'/tally?from=' + result.id}><RotateCcw size={13} aria-hidden /> 修改条件</Link>}
          <AuditEvidence result={result} />
          <button type="button" className="btn btn-xs btn-primary" disabled={verify.busy || result.replay?.available === false}
            onClick={() => void verify.run(async () => {
              setChecked(undefined)
              setChecked(await send<Verification>('/records/' + result.id + '/verify'))
            })}>
            <ShieldCheck size={14} aria-hidden /> {verify.busy ? '核验中…' : '一键离线核验'}
          </button>
        </div>
      </header>
      {result.trust_label && !/^L[123]$/.test(result.trust_label) && <p className="tg-meta">{result.trust_label}</p>}
      {result.replay?.available === false && <p className="tg-note">当前环境缺少原版方法或依赖，仍可查看封存的原件。</p>}
      {result.excluded_corrections?.map(entry => <p className="tg-warn" key={entry.id}>
        <strong>已排除的历史更正</strong>　{entry.reason}　事件编号 <code>{entry.id}</code>
      </p>)}
      {result.notices.map((n: Data) => <p className="tg-note" key={n.id}>
        {n.kind === 'reviewed' ? '人工复核' : n.kind === 'corrected' ? '已被更正' : '已撤回'} · {n.reason}
        {n.details.operations?.length > 0 && <> · 涉及 {n.details.operations.map((x: string) => operations[x]).join('、')}</>}
        {n.details.replacement && <Link className="tg-link" to={'/tally/records/' + n.details.replacement}>查看更正</Link>}
      </p>)}
      {result.analysis && result.validity?.state === 'partial' && <Retained result={result} onDone={onDone} />}
      {!r.learned && (result.analysis || raw) && result.request?.question && <>
        <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>原话　{result.request.question}</p>
        {(result.plan as Data)?.context?.intent?.summary?.map((s: string, i: number) => <p key={i}>{s}</p>)}
      </>}
      {checked && !verify.error && <Review checked={checked} result={result} />}
      <ErrorLine message={verify.error} />
      {(result.analysis || raw) && <Summary result={result} />}
      {result.analysis && <ClaimLimits analysis={result.analysis} />}
    </section>
    {result.analysis && <Views result={result} />}
    {raw && <section className="tg-panel"><StateTable point={points[0]} r={r} /></section>}
    {result.investigation && <InvestigationResult result={result} builder={builder} onRefresh={onRefresh} onDone={onDone} enabled={enabled} />}
    {result.version_analysis && <VersionResult result={result} />}
    {result.report && <Report result={result} enabled={enabled} />}
    {r.learned && <section className="tg-panel tg-stack"><h2>问题与证据范围</h2>
      <p>本版执行结构　{r.description}</p>
      <p>统计总体　{r.population}</p>
      {result.request?.question && <p style={{ whiteSpace: 'pre-wrap' }}>原话　{result.request.question}</p>}
      {(result.plan as Data)?.context?.intent?.summary && !(result.plan as Data)?.context?.intent?.preview?.glossary_version &&
        <p className="tg-warn">下列为当时保存的旧问数说明。旧版可能将文字说明列为总体，请另核原发布的执行条件。</p>}
      {(result.plan as Data)?.context?.intent?.summary?.map((s: string, i: number) => <p key={i}>{s}</p>)}
      {points.map((ep: Data) => {
        const proof = ep.coverage?.base?.obligation
        return proof && <p key={ep.id}>{ep.side === 'reference' ? '对照' : '本期'}　按日核对应报 {proof.expected}，实收 {proof.observed}，
          {proof.assurance?.verified_empty_days?.length > 0 && <>已核验无业务记录 {proof.assurance.verified_empty_days.length} 天，</>}
          范围内 {proof.in_scope}，各输入分别计入 {Object.values(proof.qualified).join(' / ')} 条
          {proof.zeros && <>，统计总体 {proof.population}，范围内各项均无资格 {proof.ineligible}，各项计入值为零 {Object.values(proof.zeros).join(' / ')} 条。
            {Object.values(proof.qualified).includes(0) && '空计入集的加法结果为零，未观测到该输入的实际值。'}</>}</p>
      })}
      <p className="tg-meta">原件核验会重新检查键、计入条件和计算。业务含义以批准定义和已确认范围为准，变化贡献不能单独证明业务原因。</p>
    </section>}
    {points.map((ep: Data) => ep.axis_search && <section key={ep.id} className="tg-panel tg-stack">
      <h2>为什么选择这个分区</h2><p>{ep.axis_search.criterion}</p>
      {ep.axis_search.candidates.map((x: Data) => <p key={x.axis}>{x.axis === ep.axis_search.selected && '已选 · '}
        {x.label}　{fmt(x.concentration)}　{ x.members } 个成员</p>)}
      {ep.axis_search.rejected.map((x: Data) => <p key={x.axis}>{x.label} · {x.reason}</p>)}
    </section>)}
    <NextSteps result={result} enabled={enabled} builder={builder} onDone={onDone} onRefresh={onRefresh} />
    {r.learned && builder && (result.analysis?.views.C06 || result.analysis?.views.C05) &&
      <Probe key={`probe:${result.id}`} uid={result.id} enabled={enabled} />}
    {r.learned && result.analysis && <Revision key={`revision:${result.id}`} result={result} builder={builder} onDone={onDone} />}
    {result.analysis && enabled && r.uses.includes('explore') && !r.needs_types &&
      <SemanticQuestion key={JSON.stringify([result.id, result.fingerprint, askRefresh])}
        releases={[r]} previous={result.id} scope={result.request.source_ids} onDone={onDone} />}
  </div>
}

function Revision({ result, builder, onDone }: {result: Result; builder: boolean; onDone: Done}) {
  const navigate = useNavigate()
  const [preview, show] = useState<Data>()
  const job = useJob()
  const old = result.superseded
  const revise = () => job.run(async () => {
    const study = await send<Data>('/releases/' + result.release.release_id + '/revise', { analysis: result.id })
    navigate('/tally/models?study=' + study.id)
  })
  const restate = () => job.run(async () => {
    const path = '/records/' + result.id + '/restate'
    const release_id = old?.current
    if (!preview) show(await send<Data>(path, { release_id }))
    else onDone(await send<Result>(path, { release_id, plan_id: preview.plan.plan_id, key: actionKey() }))
  })
  return <div className="tg-stack">
    {builder && result.release.active && !result.release.paused && <div>
      <button className="btn" onClick={revise} disabled={job.busy}>将疑点带回建模，修订当前定义</button>
    </div>}
    {old && <div className="tg-note">
      <p>{old.reason}</p>
      {preview && <>
        <p>原定义　{preview.before}</p>
        <p>当前定义　{preview.after}</p>
        <p>{preview.origin.semantic_changes?.length ? '定义变化项　' + preview.origin.semantic_changes.join('、') : '可执行业务含义未变'}
          {preview.origin.fixed_groups?.length ? ' · 沿用原分析轴' : ''}</p>
        <p>{preview.origin.same_batch ? '原来源批次一致' : '同时发生来源变化，不能单独归于规则'}</p>
        <Raw title="核对新定义下的独立请求" data={preview.plan} />
      </>}
      <button className="btn" disabled={job.busy || !!preview && preview.plan.status !== 'ready'} onClick={restate}>
        {preview ? '保持原期间和限定，按当前版本重新计算' : '预览按当前版本重述'}</button>
    </div>}
    {result.origin?.kind === 'restate' && <p>独立重述 · {result.origin.same_batch ? '同批次' : '来源也有变化'} ·
      <Link className="tg-link" to={'/tally/records/' + result.origin.original}>核对原版本结果</Link></p>}
    <ErrorLine message={job.error} />
  </div>
}
