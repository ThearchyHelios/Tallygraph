import { useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Archive, ArrowRight, CalendarRange, CheckCircle2, CircleHelp, Clock3, FileSearch,
  GitBranch, GitCompareArrows, Info, ListChecks, PauseCircle, ShieldCheck, Split, TriangleAlert,
} from 'lucide-react'
import type {
  TallyAmendment, TallyAmendmentProposal, TallyEvidenceDirection, TallyInvestigationPlanV4,
  TallyInvestigationRecordV4, TallyKnowledgeDiffPreview, TallyLogCoverage, TallyLogSourceBinding,
  TallyMechanismTemplate,
} from '@agentlab/sdk'
import { actionKey, investigationEdition, investigations, short, stamp, useJob, useRemote,
  type Catalog, type Release } from './api'
import { ErrorLine, Field, Table, hasRestrictedPath, maskRestrictedPath, screenDisclosure } from './common'
import { Instant } from './Temporal'
import { BudgetMeters } from './charts'
import { EmptyState, SectionCard, StatusPill, type PillTone } from './ui/primitives'

type Done = (result: TallyInvestigationRecordV4) => void
const directions = { unobserved: '未观测', supported: '有支持', refuted: '有反证', conflicted: '证据冲突' }
const directionTones: Record<TallyEvidenceDirection, PillTone> = {
  unobserved: 'neutral', supported: 'good', refuted: 'danger', conflicted: 'caution',
}
const statuses = { active: '待核验', deferred: '等待前提', withdrawn: '已撤回' }
const conditions = [
  ['obligation_proven', '登记义务'], ['visibility_proven', '可见范围'],
  ['closed_watermark_proven', '闭合水位'], ['detection_capability_proven', '检测能力'],
] as const
const materialNames = {
  same_version_partition_completion: '同版补齐分区', late_arriving_evidence: '迟到证据', cross_version_restatement: '跨版重述',
}

function Direction({ value }: { value: TallyEvidenceDirection }) {
  return <StatusPill tone={directionTones[value]}>{directions[value]}</StatusPill>
}

function EvidenceCounts({ support, refute }: { support: number; refute: number }) {
  return <span className="tg-v4-counts">
    <span>支持 <b>{support}</b></span><span>反证 <b>{refute}</b></span>
  </span>
}

function Coverage({ proof }: { proof: TallyLogCoverage }) {
  const closed = proof.absent_refutation_allowed && !proof.truncated && conditions.every(([key]) => proof[key])
  return <div className="tg-v4-coverage" role="group" aria-label="覆盖条件核验">
    <ul className="tg-v4-conditions">
      {conditions.map(([key, label]) => <li key={key} data-proven={proof[key]}>
        {proof[key] ? <CheckCircle2 size={16} aria-hidden /> : <CircleHelp size={16} aria-hidden />}
        <span>{label}</span><small>{proof[key] ? '已核验' : '有缺口'}</small>
      </li>)}
    </ul>
    <div className="tg-ops-notice" data-tone={closed ? 'good' : 'caution'}>
      <strong>{closed ? '四项条件已满足，缺失事件可用作反证。' : '未见事件不能作为反证。'}
        {proof.truncated && '读取已截断。'}</strong>
      {proof.gaps.length > 0 && <ul>{proof.gaps.map(gap => <li key={gap}>{gap}</li>)}</ul>}
    </div>
  </div>
}

function RecordSet({ label, ids, tone }: { label: string; ids: string[]; tone: PillTone }) {
  return <div className="tg-v4-list">
    <div><StatusPill tone={tone}>{label} · {ids.length}</StatusPill></div>
    {ids.length > 0 && <div className="tg-line">
      {ids.map(id => <a className="tg-link" href={'/tally/records/' + encodeURIComponent(id)} key={id}>{id}</a>)}
    </div>}
  </div>
}

const changes = { added: '新增', removed: '移除', modified: '修改', conflict: '冲突' }
const changeTones: Record<keyof typeof changes, PillTone> = {
  added: 'good', removed: 'danger', modified: 'accent', conflict: 'caution',
}

// Diff paths and cells can reference or contain internal fields. Mask them for display
// without changing the server's comparison, conflict decision or approval digest.
function diffValue(value: unknown, pathRestricted: boolean) {
  if (pathRestricted) return value == null ? '—' : '受限字段（已脱敏）'
  if (value == null) return '—'
  if (typeof value !== 'object') return String(value)
  const { value: safe, masked } = screenDisclosure(value)
  const text = JSON.stringify(safe)
  return masked ? text + '（含受限字段）' : text
}

export function KnowledgeDiff({ preview, paused = [] }: { preview: TallyKnowledgeDiffPreview; paused?: string[] }) {
  const held = paused.filter(id => !preview.invalidated_record_ids.includes(id))
  return <section className="tg-stack tg-v4-diff" aria-label="三方差异">
    <div className="tg-line"><h3>三方差异</h3>
      <StatusPill tone={preview.has_conflicts ? 'caution' : 'good'}>
        {preview.has_conflicts ? '存在冲突，需人工裁决' : '未发现冲突'}
      </StatusPill>
    </div>
    {preview.changes.length ? <Table title="逐项比较修订建议" headers={['变更项', '原发布', '本地现行版', '提案']}>
      {preview.changes.map(c => {
        const restricted = hasRestrictedPath(c.path)
        return <tr key={c.path} data-change={c.change_kind}>
          <th scope="row"><div className="tg-line">
            <StatusPill tone={changeTones[c.change_kind]}>{changes[c.change_kind]}</StatusPill>
            {restricted ? maskRestrictedPath(c.path) : c.path}</div>
            {c.conflict_reason && <small className="tg-warn">{c.conflict_reason.replace(/\bprivate_[A-Za-z0-9_]+\b/gi, '[受限字段]')}</small>}</th>
          {[c.base_value, c.local_value, c.proposed_value].map((v, i) =>
            <td key={i}>{diffValue(v, restricted)}</td>)}
        </tr>
      })}
    </Table> : <p>当前提案没有修改定义。</p>}
    <p>保留本地例外　{preview.local_exceptions_preserved.map(path => hasRestrictedPath(path) ? maskRestrictedPath(path) : path).join('、') || '无'}</p>
    {held.length > 0 && <RecordSet label="仍暂停的原件" ids={held} tone="caution" />}
    <div className="tg-v4-split">
      <RecordSet label="失效原件" ids={preview.invalidated_record_ids} tone="danger" />
      <RecordSet label="保留原件" ids={preview.preserved_record_ids} tone="good" />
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
  return <div className="tg-stack tg-v4-review">
    <div className="tg-line">
      <div><strong>修订建议</strong><p>{draft.estimated_impact_summary}</p></div>
      <button type="button" className="btn tg-actions" onClick={check} disabled={job.busy}>
        <GitCompareArrows size={15} aria-hidden />预览三方差异</button></div>
    <ErrorLine message={job.error || current.error} />
    {preview && <KnowledgeDiff preview={preview} paused={paused} />}
    {status?.linked_study_id ? <p role="status">已提交建模任务　{status.linked_study_id}</p>
      : preview && builder && status?.status === 'draft_proposal' && <div className="tg-action-bar">
        <label className="tg-pick"><input type="checkbox" checked={approved} onChange={e => approve(e.target.checked)} />
          已复核影响范围，同意提交建模。发布仍需审批。</label>
        <button type="button" className="btn btn-primary" disabled={!approved || job.busy}
          onClick={() => submit(preview)}>提交建模复核</button>
      </div>}
  </div>
}

function Hypothesis({ item }: { item: TallyInvestigationPlanV4['hypotheses'][number] }) {
  const { status, predictions } = item
  const singleVerdict = predictions.length === 1 && predictions[0].direction === status
  return <article className="tg-v4-hypothesis">
    <div className="tg-line">
      <h3>{item.label}</h3>
      {status === 'active' || status === 'deferred' || status === 'withdrawn'
        ? <StatusPill>{statuses[status]}</StatusPill> : <Direction value={status} />}
      {item.is_definition_defect && <StatusPill tone="caution" icon={<TriangleAlert size={13} aria-hidden />}>定义缺陷</StatusPill>}
    </div>
    <p>{item.proposition}</p>
    {predictions.map(pred => <div className="tg-v4-prediction" key={pred.prediction_id}>
      <div className="tg-line">
        {!singleVerdict && <Direction value={pred.direction} />}
        <strong>{pred.target_role} · 预期{pred.expected_outcome === 'absent' ? '缺失' : '出现'}</strong>
        <code className="tg-meta">{pred.prediction_id}</code>
      </div>
      <div className="tg-line">
        <StatusPill>独立来源 {pred.distinct_independent_origins}</StatusPill>
        <EvidenceCounts support={pred.support_refs.length} refute={pred.refute_refs.length} />
      </div>
    </div>)}
  </article>
}

function Timeline({ plan, label }: { plan: TallyInvestigationPlanV4; label: (id: string) => string }) {
  const rounds = plan.steps.filter(step => step.action_kind === 'log_probe')
  return <SectionCard className="tg-ops" title="核验与改向" icon={<GitBranch size={17} aria-hidden />}
    badge={<StatusPill tone={plan.redirects.length ? 'accent' : 'neutral'}>
      {plan.redirects.length ? '改向 ' + plan.redirects.length + ' 次' : '尚未改向'}
    </StatusPill>}>
    {!rounds.length && <p>尚未执行日志核验。</p>}
    <ol className="tg-v4-timeline tg-ops-track">
      {rounds.map(step => {
        const probe = plan.probes.find(r => r.probe_id === step.probe_result_id)
        if (!probe) return null
        const proof = probe.coverage_proof
        return <li key={probe.probe_id}>
          <div className="tg-ops-item">
            <div className="tg-line">
              <StatusPill tone="accent">第 {step.round_number} 轮</StatusPill>
              <h3>{step.target_hypothesis_ids.map(label).join('、')}</h3>
              <EvidenceCounts support={probe.support_count} refute={probe.refute_count} />
              <small className="tg-actions">知识截止 {stamp(proof.known_at)}</small>
            </div>
            <Coverage proof={proof} />
            <div className="tg-line">
              {probe.overlap_minutes != null && <strong><Clock3 size={14} aria-hidden /> 暴露时长 {probe.overlap_minutes} 分钟</strong>}
              <p>{probe.elapsed_exposure_only_notice}</p>
            </div>
            <details className="tg-details tg-v4-proof"><summary>覆盖证明 · {short(proof.proof_id)}</summary>
              <code>{proof.proof_id}</code><p>来源水位　{proof.watermark_utc ? stamp(proof.watermark_utc) : '未提供'}</p>
            </details>
          </div>
          {plan.redirects.filter(r => r.at_round === step.round_number).map(r =>
            <aside className="tg-v4-pivot" key={r.redirect_id}>
              <div className="tg-line">
                <h3><Split size={17} aria-hidden /> 第 {r.at_round} 轮改向 · {label(r.from_hypothesis_id)} → {label(r.to_hypothesis_id)}</h3>
                <Direction value={r.trigger_evidence_direction} />
              </div>
              <p>{r.reason}</p>
              <dl>
                <dt>触发预测</dt><dd><code>{r.trigger_prediction_id}</code></dd>
                {r.trigger_coverage_proof_id && <><dt>触发证明</dt><dd><code>{r.trigger_coverage_proof_id}</code></dd></>}
                {r.trigger_evidence_refs.length > 0 && <><dt>证据引用</dt>
                  <dd>{r.trigger_evidence_refs.map(ref => <code key={ref}>{ref}</code>)}</dd></>}
              </dl>
            </aside>)}
        </li>
      })}
    </ol>
  </SectionCard>
}

export function InvestigationEvidence({ plan, builder = false }: { plan: TallyInvestigationPlanV4; builder?: boolean }) {
  const names = new Map(plan.hypotheses.map(h => [h.hypothesis_id, h.label]))
  const label = (id: string) => names.get(id) ?? id
  return <div className="tg-stack tg-v4">
    <aside className="tg-v4-boundary" aria-label="因果边界">
      <Info size={18} aria-hidden />
      <div><strong>{plan.causal_boundary.disclosure}</strong><p>{plan.unknown_alternatives_notice}</p></div>
    </aside>
    {plan.claim_pauses.map(pause => <section className="tg-panel tg-stack tg-v4-pause" key={pause.pause_id}>
      <div className="tg-ops-notice" data-tone="caution" role="status">
        <h3><PauseCircle size={16} aria-hidden /> 声明已暂停 · {label(pause.defect_hypothesis_id)}</h3>
        <p>{pause.reason}</p>
      </div>
      <div className="tg-v4-split">
        <RecordSet label="暂停原件" ids={pause.affected_record_ids} tone="caution" />
        <RecordSet label="保留原件" ids={pause.preserved_record_ids} tone="good" />
      </div>
      {plan.amendment_proposals.filter(d => d.pause_id === pause.pause_id).map(d =>
        <AmendmentReview draft={d} builder={builder} paused={pause.affected_record_ids} key={d.proposal_id} />)}
    </section>)}
    <SectionCard className="tg-ops" title="竞争假设" icon={<ListChecks size={18} aria-hidden />}
      badge={<StatusPill>{plan.hypotheses.length} 项</StatusPill>}>
      <div className="tg-v4-hyp-grid">
        {plan.hypotheses.map(h => <Hypothesis item={h} key={h.hypothesis_id} />)}
      </div>
    </SectionCard>
    <Timeline plan={plan} label={label} />
    {plan.material_updates.length > 0 && <SectionCard className="tg-ops" title="材料更新">
      {plan.material_updates.map((u, i) => <div className="tg-line" key={i}>
        <strong>{materialNames[u.kind]}</strong>
        {u.kind === 'late_arriving_evidence' && u.prior_known_at && u.new_known_at
          && <span>{stamp(u.prior_known_at)} → {stamp(u.new_known_at)}</span>}
        <StatusPill tone={u.preserves_prior_comparison ? 'good' : 'caution'}>
          {u.preserves_prior_comparison ? '保留原数学比较' : '需要完整重述'}
        </StatusPill>
      </div>)}
    </SectionCard>}
  </div>
}

export function InvestigationV4({ record, builder, onDone }: {
  record: TallyInvestigationRecordV4; builder: boolean; onDone: Done
}) {
  const plan = record.investigation
  const job = useJob()
  const [verifiedDigest, mark] = useState<string>()
  const [late, setLate] = useState('')
  const [probe, selectProbe] = useState(plan.probes[0]?.probe_id ?? '')
  const paused = record.notices.some(n => n.kind !== 'reviewed')
  const hasBudget = plan.consumed.rounds_used < plan.budget.max_rounds
    && plan.consumed.queries_used < plan.budget.max_queries && plan.stopping_reason !== 'budget_exhausted'
  const canAdvance = builder && !paused && !plan.claim_pauses.length && hasBudget
  const verify = () => job.run(async () => {
    mark(undefined)
    const result = await investigations.verifyInvestigationV4(record.id)
    if (!result.verified || result.id !== record.id || result.scope !== 'offline' || result.envelope_digest !== plan.envelope_digest) {
      throw new Error('离线复核结果与当前原件不一致，请刷新后重试。')
    }
    mark(result.envelope_digest)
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
    <SectionCard className="tg-ops" title={plan.subject + ' · 多轮调查'} icon={<FileSearch size={19} aria-hidden />}
      badge={<StatusPill tone="accent">修订 {plan.plan_revision}</StatusPill>}
      subtitle={<span className="tg-v4-times">
        <span><CalendarRange size={14} aria-hidden /> {stamp(plan.window_start)} 至 {stamp(plan.window_end)}</span>
        <span><Clock3 size={14} aria-hidden /> 知识截止 {stamp(plan.known_at)}</span>
      </span>}
      actions={<>
        {verifiedDigest && verifiedDigest === plan.envelope_digest && <span role="status">
          <StatusPill tone="good" icon={<CheckCircle2 size={14} aria-hidden />}>封存核验通过</StatusPill></span>}
        <button className="btn" type="button" onClick={verify} disabled={job.busy}>
          <ShieldCheck size={15} aria-hidden />离线复核</button>
      </>}>
      <BudgetMeters items={[
        { label: '轮次', used: plan.consumed.rounds_used, limit: plan.budget.max_rounds },
        { label: '查询', used: plan.consumed.queries_used, limit: plan.budget.max_queries, unit: '次' },
        { label: '读取', used: plan.consumed.rows_read, limit: plan.budget.max_rows, unit: '行' },
        { label: '模型调用', used: plan.consumed.model_calls_used, limit: plan.budget.max_model_calls, unit: '次' },
      ]} />
      <div className="tg-line">
        <p>{plan.stopping_explanation || '仍有待核验的预测。'}</p>
        {canAdvance && !plan.stopping_reason &&
          <button className="btn btn-primary tg-actions" type="button" disabled={job.busy}
            onClick={() => advance()}>核验下一轮<ArrowRight size={15} aria-hidden /></button>}
      </div>
      {paused && <p className="tg-ops-notice tg-warn" data-tone="caution">原件已暂停或发生变更，请核对后续修订。</p>}
      {canAdvance && plan.probes.length > 0 &&
        <div className="tg-action-bar tg-ops-controls">
          <Field label="重查预测"><select className="field" value={probe} onChange={e => selectProbe(e.target.value)}>
            {plan.steps.filter(s => s.probe_result_id).map(s => <option key={s.probe_result_id} value={s.probe_result_id!}>
              第 {s.round_number} 轮 · {s.discriminating_prediction_ids.join('、')}
            </option>)}
          </select></Field>
          <Instant label="迟到证据截止" value={late} onChange={setLate} />
          <button className="btn" type="button" disabled={job.busy || !late || Date.parse(late) <= Date.parse(plan.known_at)}
            onClick={() => advance(late)}>复核迟到证据</button>
        </div>}
      <ErrorLine message={job.error} />
    </SectionCard>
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
  return <form className="tg-stack" aria-label="发起多轮调查" onChange={() => renew(actionKey())}
    onSubmit={e => { e.preventDefault(); void run(new FormData(e.currentTarget)) }}>
    <fieldset className="tg-stack tg-ops-group" disabled={job.busy}>
      <legend>1. 调查范围与指标</legend>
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
    </fieldset>
    <fieldset className="tg-stack tg-ops-group" disabled={job.busy}>
      <legend>2. 只读日志源与字段映射</legend>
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
    </fieldset>
    <fieldset className="tg-stack tg-ops-group" disabled={job.busy}>
      <legend>3. 四项覆盖前提核验</legend>
      <p>仅勾选已核验的条件。闭合水位由日志目录提供。</p>
      <div className="tg-toggles">
        <label><input type="checkbox" name="obligation" />必须登记</label>
        <label><input type="checkbox" name="visibility" />完整可见</label>
        <label><input type="checkbox" name="detection" />具备检测能力</label>
        <label><input type="checkbox" name="independent" />独立于指标来源</label>
      </div>
    </fieldset>
    <fieldset className="tg-stack tg-ops-group" disabled={job.busy}>
      <legend>4. 竞争假设配置</legend>
      <Field label="假设来源"><select className="field" value={provider} onChange={e => choose(e.target.value)}>
        <option value="">手动提出，先核验一轮</option>
        {models.data?.providers.map(m => <option key={m.id} value={m.id}>{m.model} · {m.host}</option>)}
      </select></Field>
      <div className="tg-v4-split">{['A', 'B'].map(id => <div key={id} className="tg-ops-item">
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
    </fieldset>
    <div className="tg-action-bar tg-ops-footer">
      <p>最多 6 轮、8 次模型调用、12 次查询、50,000 行。支持定义缺陷的证据会暂停关联原件。</p>
      <button className="btn btn-primary" disabled={job.busy || !entry || (Boolean(provider) && !destination)} type="submit">
        {job.busy ? '正在核验…' : destination ? '授权自主调查' : '核验第一轮'}</button>
    </div>
    <ErrorLine message={job.error || sources.error || models.error} />
  </form>
}

function TemplateSearch() {
  const [items, show] = useState<TallyMechanismTemplate[]>()
  const job = useJob()
  return <SectionCard className="tg-ops" title="匹配机制模板" icon={<FileSearch size={17} aria-hidden />}
    subtitle="只列出满足全部前提的候选。仍需单独核验证据。">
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
  </SectionCard>
}

export function InvestigationDeskV4({ catalog, onDone }: { catalog: Catalog; onDone: Done }) {
  const history = useRemote<{ records: { id: string; edition?: string; name: string; created_at: string }[] }>(
    '/records?kind=investigation')
  const saved = history.data?.records.filter(row => row.edition === investigationEdition)
  const releases = catalog.releases.filter(r => r.active && !r.paused && r.uses.includes('investigation') && r.operations.includes('C09'))
  const canCreate = catalog.builder && releases.length > 0
  const archive = <SectionCard className="tg-ops" title="已封存的调查" icon={<Archive size={17} aria-hidden />}>
    <ErrorLine message={history.error} />
    {!saved && !history.error && <p role="status">正在读取调查…</p>}
    {saved?.length === 0 && <EmptyState icon={<Archive size={18} />} title="暂无多轮调查原件" />}
    {saved && saved.length > 0 && <div className="tg-v4-archive">
      {saved.map(row => <Link className="tg-link" to={'/tally/records/' + row.id} key={row.id}>
        <span>{row.name}<small>{stamp(row.created_at)} · {short(row.id)}</small></span>
        <ArrowRight size={14} aria-hidden />
      </Link>)}
    </div>}
  </SectionCard>
  return <div className="tg-columns tg-v4">
    <div className="tg-stack">
      {canCreate && archive}
      <TemplateSearch />
    </div>
    {canCreate ? <SectionCard className="tg-ops" title="发起多轮调查" icon={<GitBranch size={18} aria-hidden />}>
      <NewInvestigation releases={releases} onDone={onDone} />
    </SectionCard> : <div className="tg-stack">
      <p>{catalog.builder ? '当前没有获准调查的发布。请在历史记录中选择已有原件复核。'
        : '选择已封存的调查，核对竞争假设、证据方向与覆盖缺口。'}</p>
      {archive}
    </div>}
  </div>
}
