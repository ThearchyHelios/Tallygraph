import { useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowRight, CheckCircle2, CircleHelp, GitBranch, PauseCircle, ShieldCheck } from 'lucide-react'
import type {
  TallyAmendment, TallyAmendmentProposal, TallyEvidenceDirection, TallyInvestigationPlanV4,
  TallyInvestigationRecordV4, TallyKnowledgeDiffPreview, TallyLogCoverage, TallyLogSourceBinding,
  TallyMechanismTemplate,
} from '@agentlab/sdk'
import { actionKey, investigationEdition, investigations, short, stamp, useJob, useRemote,
  type Catalog, type Release } from './api'
import { ErrorLine, Field, Table } from './common'
import { Instant } from './Temporal'

type Done = (result: TallyInvestigationRecordV4) => void
const directions = { unobserved: '未观测', supported: '有支持', refuted: '有反证', conflicted: '证据冲突' }
const statuses = { ...directions, active: '待核验', deferred: '等待前提', withdrawn: '已撤回' }
const conditions = [
  ['obligation_proven', '登记义务'], ['visibility_proven', '可见范围'],
  ['closed_watermark_proven', '闭合水位'], ['detection_capability_proven', '检测能力'],
] as const
const materialNames = {
  same_version_partition_completion: '同版补齐分区', late_arriving_evidence: '迟到证据', cross_version_restatement: '跨版重述',
}

function Direction({ value }: { value: TallyEvidenceDirection }) {
  return <span data-direction={value} className="tg-pill tg-v4-direction">{directions[value]}</span>
}

function Coverage({ proof }: { proof: TallyLogCoverage }) {
  return <div className="tg-v4-coverage">
    <div className="tg-line">
      {conditions.map(([key, label]) => <span key={key} className={'tg-pill ' + (proof[key] ? 'good' : 'caution')}>
        {proof[key] ? <CheckCircle2 size={13} aria-hidden /> : <CircleHelp size={13} aria-hidden />}
        {label} · {proof[key] ? '已核验' : '有缺口'}
      </span>)}
    </div>
    {proof.absent_refutation_allowed
      ? <p>四项条件已满足，缺失事件可用作反证。</p>
      : <><p className="tg-warn">未见事件不能作为反证。{proof.truncated && '读取已截断。'}</p>
        {proof.gaps.map(gap => <p key={gap}>{gap}</p>)}</>}
  </div>
}

function RecordSet({ label, ids }: { label: string; ids: string[] }) {
  return <div className="tg-v4-list"><strong>{label} · {ids.length}</strong>
    {ids.map(id => <a className="tg-link" href={'/tally/records/' + encodeURIComponent(id)} key={id}>{id}</a>)}
  </div>
}

const changes = { added: '新增', removed: '移除', modified: '修改', conflict: '冲突' }

export function KnowledgeDiff({ preview, paused = [] }: { preview: TallyKnowledgeDiffPreview; paused?: string[] }) {
  const held = paused.filter(id => !preview.invalidated_record_ids.includes(id))
  return <section className="tg-stack" aria-label="三方差异">
    <div className="tg-line"><h3>三方差异</h3>
      <strong className={preview.has_conflicts ? 'tg-warn' : 'tg-positive'}>
        {preview.has_conflicts ? '存在冲突，需人工裁决' : '未发现冲突'}
      </strong>
    </div>
    {preview.changes.length ? <Table title="逐项比较修订建议" headers={['变更项', '原发布', '本地现行版', '提案']}>
      {preview.changes.map(c => <tr key={c.path}>
        <th scope="row">{c.path}<small className={c.change_kind === 'conflict' ? 'tg-warn' : ''}>
          {changes[c.change_kind]} {c.conflict_reason}</small></th>
        {[c.base_value, c.local_value, c.proposed_value].map((v, i) =>
          <td key={i}>{v == null ? '—' : typeof v === 'object' ? JSON.stringify(v) : String(v)}</td>)}
      </tr>)}
    </Table> : <p>当前提案没有修改定义。</p>}
    <p>保留本地例外　{preview.local_exceptions_preserved.join('、') || '无'}</p>
    {held.length > 0 && <div className="tg-warn"><RecordSet label="仍暂停的原件" ids={held} /></div>}
    <div className="tg-v4-split">
      <RecordSet label="失效原件" ids={preview.invalidated_record_ids} />
      <RecordSet label="保留原件" ids={preview.preserved_record_ids} />
    </div>
  </section>
}

function AmendmentReview({ draft, builder, paused }: { draft: TallyAmendmentProposal; builder: boolean; paused: string[] }) {
  const job = useJob()
  const [preview, show] = useState<TallyKnowledgeDiffPreview>()
  const [submitted, setSubmitted] = useState<TallyAmendment>()
  const [approved, approve] = useState(false)
  const current = useRemote<{ amendments: TallyAmendment[] }>('/v2/amendments')
  const status = submitted ?? current.data?.amendments.find(d => d.proposal_id === draft.proposal_id)
  const check = () => job.run(async () => {
    approve(false)
    show(undefined)
    show(await investigations.previewAmendmentDiff(draft.proposal_id))
  })
  const submit = (diff: TallyKnowledgeDiffPreview) => job.run(async () => {
    if (!approved) return
    setSubmitted(await investigations.submitAmendment(draft.proposal_id, { approved: true, diff_digest: diff.diff_digest }))
  })
  return <div className="tg-stack">
    <div className="tg-line"><strong>修订建议</strong><span>{draft.estimated_impact_summary}</span>
      <button type="button" className="btn btn-ghost" onClick={check} disabled={job.busy}>预览三方差异</button></div>
    <ErrorLine message={job.error || current.error} />
    {preview && <KnowledgeDiff preview={preview} paused={paused} />}
    {status?.linked_study_id ? <p role="status">已提交建模任务　{status.linked_study_id}</p>
      : preview && builder && status?.status === 'draft_proposal' && <div className="tg-line">
        <label className="tg-pick"><input type="checkbox" checked={approved} onChange={e => approve(e.target.checked)} />
          已复核影响范围，同意提交建模。发布仍需审批。</label>
        <button type="button" className="btn btn-primary" disabled={!approved || job.busy}
          onClick={() => submit(preview)}>提交建模复核</button>
      </div>}
  </div>
}

export function InvestigationEvidence({ plan, builder = false }: { plan: TallyInvestigationPlanV4; builder?: boolean }) {
  const names = new Map(plan.hypotheses.map(h => [h.hypothesis_id, h.label]))
  const label = (id: string) => names.get(id) ?? id
  return <div className="tg-stack tg-v4">
    <aside className="tg-note" aria-label="因果边界">
      <strong>{plan.causal_boundary.disclosure}</strong><p>{plan.unknown_alternatives_notice}</p>
    </aside>
    {plan.claim_pauses.map(pause => <section className="tg-panel tg-stack tg-v4-pause" key={pause.pause_id}>
      <h3><PauseCircle size={16} aria-hidden /> 声明已暂停 · {label(pause.defect_hypothesis_id)}</h3>
      <p>{pause.reason}</p>
      <div className="tg-v4-split"><RecordSet label="暂停原件" ids={pause.affected_record_ids} />
        <RecordSet label="保留原件" ids={pause.preserved_record_ids} /></div>
      {plan.amendment_proposals.filter(d => d.pause_id === pause.pause_id).map(d =>
        <AmendmentReview draft={d} builder={builder} paused={pause.affected_record_ids} key={d.proposal_id} />)}
    </section>)}
    <section className="tg-panel tg-stack">
      <h3>竞争假设 · {plan.hypotheses.length}</h3>
      {plan.hypotheses.map(h => <article className="tg-v4-entry" key={h.hypothesis_id}>
        <div className="tg-line"><strong>{h.label}</strong><span>{statuses[h.status]}</span>
          {h.is_definition_defect && <span className="tg-pill caution">定义缺陷</span>}</div>
        <p>{h.proposition}</p>
        {h.predictions.map(pred => <div className="tg-line" key={pred.prediction_id}>
          <Direction value={pred.direction} />
          <span>{pred.target_role} · 预期{pred.expected_outcome === 'absent' ? '缺失' : '出现'}</span>
          <span>独立来源 {pred.distinct_independent_origins}</span>
          <span className="tg-meta">{pred.prediction_id} · 支持 {pred.support_refs.length} / 反证 {pred.refute_refs.length}</span>
        </div>)}
      </article>)}
    </section>
    <section className="tg-panel tg-stack">
      <h3><GitBranch size={16} aria-hidden /> 核验与改向</h3>
      {!plan.redirects.length && <p>本次调查尚未改向。</p>}
      <ol className="tg-v4-timeline">
        {plan.steps.filter(s => s.action_kind === 'log_probe').map(step => {
          const probe = plan.probes.find(r => r.probe_id === step.probe_result_id)
          if (!probe) return null
          const proof = probe.coverage_proof
          return <li key={probe.probe_id}>
            <div className="tg-line"><strong>第 {step.round_number} 轮 · {step.target_hypothesis_ids.map(label).join('、')}</strong>
              <span>支持 {probe.support_count} / 反证 {probe.refute_count}</span>
              <small>知识截止 {stamp(proof.known_at)}</small></div>
            <Coverage proof={proof} />
            <p>{probe.overlap_minutes != null && <strong>暴露时长 {probe.overlap_minutes} 分钟　</strong>}
              {probe.elapsed_exposure_only_notice}</p>
            <details className="tg-details"><summary>覆盖证明 · {short(proof.proof_id)}</summary>
              <code>{proof.proof_id}</code><p>来源水位　{proof.watermark_utc ? stamp(proof.watermark_utc) : '未提供'}</p>
            </details>
            {plan.redirects.filter(r => r.at_round === step.round_number).map(r =>
              <div className="tg-note" key={r.redirect_id}>
                <div className="tg-line"><strong>第 {r.at_round} 轮改向　{label(r.from_hypothesis_id)}</strong>
                  <ArrowRight size={15} aria-label="转向" /><strong>{label(r.to_hypothesis_id)}</strong>
                  <Direction value={r.trigger_evidence_direction} /></div>
                <p>{r.reason}</p>
                <small>触发预测　{r.trigger_prediction_id}</small>
                {r.trigger_coverage_proof_id && <p>触发证明　<code>{r.trigger_coverage_proof_id}</code></p>}
                {r.trigger_evidence_refs.map(ref => <p key={ref}>证据引用　<code>{ref}</code></p>)}
              </div>)}
          </li>
        })}
      </ol>
    </section>
    {plan.material_updates.length > 0 && <section className="tg-panel tg-stack">
      <h3>材料更新</h3>
      {plan.material_updates.map((u, i) => <div className="tg-line" key={i}>
        <strong>{materialNames[u.kind]}</strong>
        {u.kind === 'late_arriving_evidence' && u.prior_known_at && u.new_known_at
          && <span>{stamp(u.prior_known_at)} → {stamp(u.new_known_at)}</span>}
        <span>{u.preserves_prior_comparison ? '保留原数学比较' : '需要完整重述'}</span>
      </div>)}
    </section>}
  </div>
}

export function InvestigationV4({ record, builder, onDone }: {
  record: TallyInvestigationRecordV4; builder: boolean; onDone: Done
}) {
  const plan = record.investigation
  const job = useJob()
  const [verified, mark] = useState(false)
  const [late, setLate] = useState('')
  const [probe, selectProbe] = useState(plan.probes[0]?.probe_id ?? '')
  const paused = record.notices.some(n => n.kind !== 'reviewed')
  const hasBudget = plan.consumed.rounds_used < plan.budget.max_rounds
    && plan.consumed.queries_used < plan.budget.max_queries && plan.stopping_reason !== 'budget_exhausted'
  const verify = () => job.run(async () => {
    mark(false)
    const result = await investigations.verifyInvestigationV4(record.id)
    mark(result.verified && result.envelope_digest === plan.envelope_digest)
  })
  const advance = (cutoff?: string) => job.run(async () => {
    onDone(await investigations.advanceInvestigationV4(record.id, {
      key: actionKey(), rounds: 1,
      ...(cutoff && { probe_id: probe, material_update: {
        update_id: actionKey(), kind: 'late_arriving_evidence', base_release_id: plan.release_id,
        target_release_id: plan.release_id, base_record_id: record.id, prior_known_at: plan.known_at,
        new_known_at: new Date(cutoff).toISOString(), preserves_prior_comparison: true,
        triggers_recomputation: 'hypothesis_update_only', summary: '按新截止时点复核迟到日志，保留原数学比较。',
      } }),
    }))
  })
  return <div className="tg-stack tg-v4">
    <section className="tg-panel tg-stack">
      <div className="tg-line">
        <h2>{plan.subject} · 多轮调查</h2><span className="tg-pill">修订 {plan.plan_revision}</span>
        <div className="tg-actions"><button className="btn btn-ghost" type="button" onClick={verify} disabled={job.busy}>
          <ShieldCheck size={15} aria-hidden /> 离线复核</button>
          {verified && <span className="tg-positive" role="status">封存核验通过</span>}</div>
      </div>
      <p>{stamp(plan.window_start)} 至 {stamp(plan.window_end)}　知识截止 {stamp(plan.known_at)}</p>
      <div className="tg-line">
        <span>轮次 {plan.consumed.rounds_used} / {plan.budget.max_rounds}</span>
        <span>查询 {plan.consumed.queries_used} / {plan.budget.max_queries}</span>
        <span>读取 {plan.consumed.rows_read} 行</span><span>模型调用 {plan.consumed.model_calls_used} 次</span>
      </div>
      <p>{plan.stopping_explanation || '仍有待核验的预测。'}</p>
      {paused && <p className="tg-warn">原件已暂停或发生变更，请核对后续修订。</p>}
      {builder && !paused && !plan.claim_pauses.length && hasBudget && <div className="tg-line">
        {!plan.stopping_reason && <button className="btn btn-primary" type="button" disabled={job.busy}
          onClick={() => advance()}>核验下一轮</button>}
        {plan.probes.length > 0 && <>
          <Field label="重查预测"><select className="field" value={probe} onChange={e => selectProbe(e.target.value)}>
            {plan.steps.filter(s => s.probe_result_id).map(s => <option key={s.probe_result_id} value={s.probe_result_id!}>
              第 {s.round_number} 轮 · {s.discriminating_prediction_ids.join('、')}
            </option>)}
          </select></Field>
          <Instant label="迟到证据截止" value={late} onChange={setLate} />
          <button className="btn btn-ghost" type="button" disabled={job.busy || !late || Date.parse(late) <= Date.parse(plan.known_at)}
            onClick={() => advance(late)}>复核迟到证据</button>
        </>}
      </div>}
      <ErrorLine message={job.error} />
    </section>
    <InvestigationEvidence plan={plan} builder={builder} />
  </div>
}

type Source = { id: string; name: string; snapshot?: string; tables: Record<string, { name: string }[]> }
type Provider = { id: string; model: string; host: string; destination: string }
const bindings = [
  ['event_id_column', '事件标识'], ['subject_column', '调查对象'], ['status_column', '状态'],
  ['event_start_column', '发生时间'], ['event_end_column', '结束时间'], ['known_at_column', '记录时间'],
  ['revision_column', '修订顺序'], ['cancelled_column', '撤销标志'],
] as const

function NewInvestigation({ releases, onDone }: { releases: Release[]; onDone: Done }) {
  const job = useJob()
  const sources = useRemote<{ sources: Source[] }>('/sources')
  const models = useRemote<{ providers: Provider[] }>('/models')
  const tables = sources.data?.sources.flatMap(source => Object.keys(source.tables).map(table => ({ source, table }))) ?? []
  const [choice, select] = useState('')
  const entry = choice && tables[Number(choice)]
  const [begin, setBegin] = useState('')
  const [end, setEnd] = useState('')
  const [known, setKnown] = useState('')
  const [provider, choose] = useState('')
  const destination = models.data?.providers.find(item => item.id === provider)
  const [key, renew] = useState(actionKey)
  const run = (form: FormData) => job.run(async () => {
    if (!entry) return
    const value = (name: string) => String(form.get(name) ?? '').trim()
    const { source, table } = entry
    const columns = Object.fromEntries(bindings.map(([field]) => [field, value(field) || undefined]))
    const release = releases.find(r => r.release_id === value('release'))!
    const scope = { subject: value('subject'), window_start: new Date(begin).toISOString(), window_end: new Date(end).toISOString() }
    const candidates = ['A', 'B']
    const links = Object.fromEntries(candidates.map(id => ['log_' + id, {
      ...columns, binding_id: 'log_' + id, source_id: source.id, source_origin_id: value('origin'), table,
      snapshot_id: source.snapshot, support_statuses: [value('state' + id)], late_minutes: Number(value('late')),
      obligation_attested: form.has('obligation'), visibility_attested: form.has('visibility'),
      detection_capability_attested: form.has('detection'), independent_of_fact_sources: form.has('independent'),
    } as TallyLogSourceBinding]))
    const common = { ...scope, key, release_id: release.release_id, bindings: links,
      known_at: new Date(known).toISOString(), anchor_record_id: value('anchor') || undefined }
    if (destination) {
      onDone(await investigations.investigateV4({ ...common,
        consent: { approved: true, provider: destination.id, destination: destination.destination },
        anomaly: { ...scope, metric_name: release.name, delta: Number(value('delta')) },
      }))
    } else {
      onDone(await investigations.investigateV4({ ...common, rounds: 1, hypotheses: candidates.map((id, i) => ({
        hypothesis_id: id, metric_release_id: release.release_id, subject: scope.subject, label: value('label' + id),
        proposition: value('proposition' + id),
        ...(form.has('defect' + id) ? { origin: 'definition_defect' as const, is_definition_defect: true as const }
          : { origin: 'driver_edge' as const }),
        predictions: [{ ...scope, prediction_id: 'p_' + id, hypothesis_id: id, target_role: 'signal',
          expected_outcome: 'present', log_binding_id: 'log_' + id, discriminates_against: [candidates[1 - i]] }],
      })) }))
    }
  })
  if (!releases.length) return <p role="status">当前没有获准调查的发布。请在历史记录中选择已有原件复核。</p>
  return <form className="tg-form tg-stack" onChange={() => renew(actionKey())}
    onSubmit={e => { e.preventDefault(); void run(new FormData(e.currentTarget)) }}>
    <fieldset className="tg-stack" disabled={job.busy}>
      <legend>发起多轮调查</legend>
      <div className="tg-v4-split">
        <Field label="已批准指标"><select name="release" className="field">
          {releases.map(r => <option value={r.release_id} key={r.release_id}>{r.name} · v{r.version}</option>)}
        </select></Field>
        <Field label="调查对象"><input required className="field" name="subject" /></Field>
        <Instant label="窗口起点" value={begin} onChange={setBegin} required />
        <Instant label="窗口终点" value={end} onChange={setEnd} required />
        <Instant label="知识截止" value={known} onChange={setKnown} required />
        <Field label="分析原件编号（可选）"><input name="anchor" className="field" /></Field>
      </div>
      <Field label="只读日志"><select className="field" required value={choice} onChange={e => select(e.target.value)}>
        <option value="">选择来源和事件表</option>
        {tables.map(({ source, table }, i) => <option value={i} key={source.id + table}>{source.name} · {table}</option>)}
      </select></Field>
      {entry && <div className="tg-v4-split" key={choice}>
        {bindings.map(([key, label], i) => <Field label={label} key={key}>
          <select className="field" name={key} required={i < 6}>
            <option value="">{i < 6 ? '选择字段' : '无'}</option>
            {entry.source.tables[entry.table].map(col => <option key={col.name}>{col.name}</option>)}
          </select>
        </Field>)}
        <Field label="来源标识（副本沿用同一标识）"><input name="origin" required className="field" /></Field>
        <Field label="迟报等待分钟"><input type="number" name="late" defaultValue={0} min={0} max={525600} required className="field" /></Field>
      </div>}
      <fieldset className="tg-toggles"><legend>仅勾选已核验条件。闭合水位由日志目录提供。</legend>
        <label><input type="checkbox" name="obligation" />必须登记</label>
        <label><input type="checkbox" name="visibility" />完整可见</label>
        <label><input type="checkbox" name="detection" />具备检测能力</label>
        <label><input type="checkbox" name="independent" />独立于指标来源</label>
      </fieldset>
      <Field label="假设来源"><select className="field" value={provider} onChange={e => choose(e.target.value)}>
        <option value="">手动提出，先核验一轮</option>
        {models.data?.providers.map(m => <option key={m.id} value={m.id}>{m.model} · {m.host}</option>)}
      </select></Field>
      <div className="tg-v4-split">{['A', 'B'].map(id => <div key={id} className="tg-stack">
        <Field label={'支持状态 ' + id}><input name={'state' + id} required className="field" /></Field>
        {!destination && <>
          <Field label={'假设 ' + id}><input name={'label' + id} maxLength={180} required className="field" /></Field>
          <Field label="可证伪的预测"><textarea name={'proposition' + id} minLength={4} required className="field" /></Field>
          <label className="tg-pick"><input type="checkbox" name={'defect' + id} />检验定义缺陷</label>
        </>}
      </div>)}</div>
      {destination && <div key={destination.destination} className="tg-stack">
        <Field label="异常差额"><input className="field" name="delta" type="number" step="any" required /></Field>
        <label className="tg-pick"><input type="checkbox" required />
          同意向 {destination.host} 的 {destination.model} 发送指标名称、对象、时点、差额、状态和预测摘要。</label>
      </div>}
      <p>最多 6 轮，8 次模型调用，12 次查询，50,000 行。支持定义缺陷的证据会暂停关联原件。</p>
      <button className="btn btn-primary" disabled={!entry || (Boolean(provider) && !destination)} type="submit">
        {job.busy ? '正在核验…' : destination ? '授权自主调查' : '核验第一轮'}</button>
    </fieldset>
    <ErrorLine message={job.error || sources.error || models.error} />
  </form>
}

function TemplateSearch() {
  const [items, show] = useState<TallyMechanismTemplate[]>()
  const job = useJob()
  return <section className="tg-panel tg-stack">
    <h3>匹配机制模板</h3>
    <p>只列出满足全部前提的候选。仍需单独核验证据。</p>
    <form className="tg-stack" onChange={() => show(undefined)} onSubmit={e => {
      e.preventDefault()
      const form = new FormData(e.currentTarget)
      void job.run(async () => {
        const terms = String(form.get('terms')).split(/[，,\n]/).map(t => t.trim()).filter(Boolean)
        show((await investigations.matchMechanismTemplates(String(form.get('kind')).trim(), terms)).templates)
      })
    }}>
      <Field label="指标类型"><input className="field" name="kind" required /></Field>
      <Field label="已满足的前提（逗号分隔）"><input className="field" name="terms" required /></Field>
      <button type="submit" className="btn btn-ghost" disabled={job.busy}>匹配候选</button>
    </form>
    <ErrorLine message={job.error} />
    {items?.length === 0 && <p role="status">没有符合前提的模板。</p>}
    {items?.map(item => <div className="tg-v4-entry" key={item.template_id}>
      <strong>{item.name}</strong><p>预测　{item.discriminating_predictions.join('、')}</p>
      <p>失效条件　{item.failure_conditions.join('、')}</p>
    </div>)}
  </section>
}

export function InvestigationDeskV4({ catalog, onDone }: { catalog: Catalog; onDone: Done }) {
  const history = useRemote<{ records: { id: string; edition?: string; name: string; created_at: string }[] }>(
    '/records?kind=investigation')
  const saved = history.data?.records.filter(row => row.edition === investigationEdition)
  const releases = catalog.releases.filter(r => r.active && !r.paused && r.uses.includes('investigation') && r.operations.includes('C09'))
  return <div className="tg-columns tg-v4">
    <div className="tg-stack">
      <section className="tg-panel tg-stack">
        <h3>已封存的调查</h3>
        <ErrorLine message={history.error} />
        {saved?.length === 0 && <p>暂无多轮调查原件。</p>}
        {saved?.map(row => <Link className="tg-link" to={'/tally/records/' + row.id} key={row.id}>
          {row.name} · {stamp(row.created_at)} <ArrowRight size={14} aria-hidden /></Link>)}
      </section>
      <TemplateSearch />
    </div>
    <section className="tg-panel">
      {catalog.builder ? <NewInvestigation releases={releases} onDone={onDone} />
        : <p>选择已封存的调查，核对竞争假设、证据方向与覆盖缺口。</p>}
    </section>
  </div>
}
