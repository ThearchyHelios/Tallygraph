import { createContext, useContext, useEffect, useId, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { BookOpen, Bot, FileCheck2, Layers, RefreshCw, Server, ShieldCheck } from 'lucide-react'
import { ApiError } from '../../api/http'
import { actionKey, read, send, useJob, useRemote, type Data } from './api'
import { ErrorLine, Field, Raw } from './common'
import { BeginRecovery, Progress, RecentActions, Recovery } from './LearnProgress'
import { LearnRegistration } from './LearnRegistration'
import { ExecutionSummary } from './ExecutionSummary'
import { historical, registrationView, type Registration } from './LearnSelection'
import { LearnTrial, Types } from './LearnTrial'
import type { Sources } from './Sources'
import { LifecycleStepper, SectionCard, StatusPill } from './ui/primitives'

// Keep the parent journey in sync with the current study without moving any study data out of Learn.
export const DefinitionReviewContext = createContext<((reviewing: boolean) => void) | null>(null)

const studySteps = ['选源启动', 'AI 盲态学习与澄清', '审核包登记', '实库试算', '提交双步审批']

function studyStep(item?: Data, registration?: Registration) {
  if (!item) return 0
  if (!registration || item.progress.status === 'interview') return 1
  if (registration.re_review_required) return 2
  if (item.progress.can_submit === true && item.trial?.feedback) return 4
  if (registration.status === 'confirmed' || item.progress.status === 'trial') return 3
  if (registration.actions.includes('register')) return 2
  return item.progress.observation_allowed ? 3 : 1
}

const learningModes: Record<string, string> = {
  openai_tools_strict: '已声明 OpenAI 严格原生工具调用。每次调用均按严格参数结构核对。',
  native_tools_strict: '已声明严格原生工具调用。每次调用均按严格参数结构核对。',
  native_tools_tolerant: '原生工具调用采用兼容模式，允许省略可选参数。工具和参数仍须通过本地校验。',
  json_schema: '已声明严格 JSON Schema。每次提交均须符合约束。',
  json_object: '接入仅保证 JSON 对象格式，字段和内容由本地校验。',
  prompt_validated: '通过提示词约束输出，结果须通过本地校验。',
}

export function ModelChoice({ providers, value, change, learning = false }: {
  providers: Data[]; value: Data; change: (v: Data) => void; learning?: boolean
}) {
  const selected = providers.find(p => p.id === value.provider && p.destination === value.destination)
  const group = useId()
  return <fieldset className="tg-stack tg-gov-models">
    <legend>允许使用的模型</legend>
    {providers.length ? <div className="tg-gov-grid">
      {providers.map(p => <label key={p.id} className="tg-gov-provider">
        <input type="radio" name={group} value={p.id} checked={selected === p}
          onChange={() => change({ provider: p.id, destination: p.destination, approved: false })} />
        <span><strong>{p.name}</strong><bdi>{p.model}</bdi><small><Server size={12} aria-hidden /> {p.host}</small></span>
        <Bot size={17} aria-hidden />
      </label>)}
    </div> : <p role="status">请先在设置中启用真实模型</p>}
    {learning && selected?.learning_output && <p className="tg-gov-banner"
      data-tone={selected.learning_output.status === 'unsupported' ? 'caution' : 'accent'}>
      {selected.learning_output.status === 'unsupported' ? '输出协议与当前模型不匹配，请在模型接入设置中重新声明。' :
        learningModes[selected.learning_output.format] ?? '此接入未声明严格输出能力，结果须通过本地校验。'}
    </p>}
    {selected && <div className="tg-gov-heading">
      <label className="tg-pick"><input type="checkbox" checked={!!value.approved}
      onChange={e => change({ ...value, approved: e.target.checked })} />
      {learning ? '我有权并同意将本次材料、历次回答、问题、已有规则、所选表的目录及所选发布指标的业务信息交给 ' + selected.host :
        '我有权将本次材料、问题、目录及必要的受限探查摘要交给 ' + selected.host + '，允许模型在只读范围内探查'}</label>
      <button className="tg-link" type="button" onClick={() => change({ approved: false })}>清除选择</button>
    </div>}
  </fieldset>
}

export { scopeText } from './LearnExecution'

type Attempt = { signature: string; id: string; seen: Set<string> }

function recoveryFor(actions: Data[], study: string | undefined, choice: string, acknowledged: string,
  begin: Data, pending?: Attempt) {
  const related = actions.filter(a => study ? a.study === study : a.usage?.kind === 'begin')
  const last = related[0]
  const active = related.find(a => a.status === 'active')
  const unsaved = study ? [] : related.filter(a => a.saved_study === false && a.status === 'unknown')
  const uncertain = study ? (last?.status === 'unknown' ? last : undefined) : unsaved.find(a => a.action === choice)
  // The index contains no materials. Check a pending form only in this tab.
  const local = pending ? unsaved.filter(a => !pending.seen.has(a.action)) : []
  const sameInput = !!pending && !study && pending.signature === JSON.stringify(['/learning', begin])
  const changed = !!(uncertain && local.includes(uncertain) && !sameInput)
  const needsSelection = !!unsaved.length && !uncertain && (choice !== 'new' || (sameInput && !!local.length))
  const blocked = !!active || changed || needsSelection || !!(uncertain && (!acknowledged || acknowledged !== uncertain.action))
  const failed = related.some(a => ['failed', 'abandoned'].includes(a.status) && !pending?.seen.has(a.action))
  return { last, active, unsaved, uncertain, changed, needsSelection, blocked, failed }
}

function nextAttempt(path: string, body: Data, actions: Data[], recovery: ReturnType<typeof recoveryFor>, pending?: Attempt) {
  if (recovery.blocked) throw new Error('请先核对最近操作和用量。')
  const signature = JSON.stringify([path, body])
  // Only a transport retry can reuse its key. Confirmed failures and
  // explicitly acknowledged unknown outcomes start new operations.
  const attempt = pending && pending.signature === signature && !recovery.failed && !recovery.uncertain
    ? pending : { signature, id: actionKey(), seen: new Set<string>(actions.map(a => a.action)) }
  return { attempt, payload: { ...body, request_id: attempt.id,
    ...(recovery.uncertain ? { acknowledge_action: recovery.uncertain.action } : {}) } }
}

function Explanation({ value, title, definition }: { value: Data; title: string; definition?: string }) {
  return <article className="tg-gov-card tg-stack">
    <div className="tg-line"><StatusPill tone="accent">{title}</StatusPill><strong>实际执行条件</strong></div>
    {definition ? <p><bdi>{definition}</bdi></p> : <ExecutionSummary rule={value} />}
    <blockquote className="tg-gov-quote"><small>候选引文</small><bdi>{value.quote}</bdi></blockquote>
  </article>
}

function StudySources({ tables }: { tables: Record<string, Data> }) {
  return <details className="tg-details">
    <summary>核对授权资料表、来源与批次</summary>
    <dl className="tg-gov-grid">
      {Object.entries(tables).map(([key, table]) => <div key={key} className="tg-gov-card">
        <dt><StatusPill>{key}</StatusPill></dt>
        <dd>{table.name} · {table.table}<br />来源 <code>{table.source_id}</code>
          <br />批次 <code>{table.snapshot_id || '未固定'}</code></dd>
      </div>)}
    </dl>
  </details>
}

function Proposal({ item, confirmed }: { item: Data; confirmed: boolean }) {
  const prop = item.proposal
  const registration = registrationView(item)
  const batch = item.control?.batch
  const name = (id: string) => item.tables[id].name + ' · ' + item.tables[id].table
  return <SectionCard title={prop.name} icon={<BookOpen size={18} aria-hidden />}
    badge={prop.unit && <StatusPill>{prop.unit}</StatusPill>}>
    <div>
      {prop.fact ? <p>明细　{name(prop.fact.table)} · 按 {prop.fact.day} 归期（{item.zone}） · 身份 {prop.fact.keys.join('、')}</p>
        : <p>仅引用已发布指标 · 按依赖版本核对（{item.zone}）</p>}
      <p>核对依据　{batch ? batch.control_table + ' · 每日批次总数' : prop.roster ? name(prop.roster.table) + ' · ' + [prop.roster.day, ...prop.roster.keys].join('、') : prop.fact ? '尚缺' : '沿用各项已登记的核对依据'}</p>
      {item.published_metrics && <div className="tg-line">
        {Object.entries<Data>(item.published_metrics).map(([tag, m]) =>
          <StatusPill key={tag}>{tag} · {m.name} · v{m.version} · {m.assurance_level}</StatusPill>)}
      </div>}
    </div>
    <div className="tg-gov-grid">
      {prop.variants.map((v: Data, i: number) =>
        <Explanation key={i} value={v} definition={registration?.options.find(o => registration.confirmed_option
          ? o.id === registration.confirmed_option : o.index === i)?.label} title={confirmed ? '登记执行稿' : '候选解释 ' + (i + 1)} />)}
    </div>
    {prop.unresolved.map((v: string, i: number) => <p className="tg-gov-banner" data-tone="caution" key={i}>{v}</p>)}
  </SectionCard>
}

export function Learn({ sources, refresh, reload, review }: {
  sources: Sources; refresh: number; reload: () => void; review: (id: string) => void
}) {
  const job = useJob()
  const [item, set] = useState<Data>()
  const [stale, invalidate] = useState(false)
  const [text, edit] = useState('')
  const [consent, choose] = useState<Data>({})
  const [shareTrial, shareResults] = useState(false)
  const [shareValues, shareData] = useState(false)
  const [picked, select] = useState<string[]>([])
  const [metrics, setMetrics] = useState<string[]>([])
  const [params, setParams] = useSearchParams()
  const initial = params.get('study') || ''
  const index = useRemote<Data>('/learning', refresh)
  const catalog = useRemote<Data>('/catalog', refresh)
  const [zone, pickZone] = useState(Intl.DateTimeFormat().resolvedOptions().timeZone)
  const [observedOnly, setObservedOnly] = useState(false)
  const [latest, repin] = useState(false)
  const [beginChoice, pickBegin] = useState('')
  const [acknowledged, setAcknowledged] = useState('')
  const [checking, checkActions] = useState(false)
  const [pending, remember] = useState<Attempt>()
  const actions: Data[] = index.data?.actions || []
  const tasks: Data[] = index.data?.tasks || []
  useEffect(() => { checkActions(false) }, [index.data])
  const providers: Data[] = index.data?.providers || []
  const approved = consent.approved && providers.some(p => p.id === consent.provider && p.destination === consent.destination)
  const tables = sources.sources.flatMap(s => Object.keys(s.tables).map(table =>
    ({ name: s.name, table, source_id: s.id, id: s.id + '/' + table })))
  const selected = tables.filter(t => picked.includes(t.id))
  const published: Data[] = (catalog.data?.releases || []).filter((r: Data) =>
    r.graph_format === 'tallygraph/2' && r.active && !r.paused && r.calendar?.zone === zone)
  const available = metrics.filter(id => published.some(r => r.release_id === id))
  const access = { consent, share_trial: shareTrial, share_values: shareValues }
  const begin = { ...access, zone, materials: text, observed_only: observedOnly,
    ...(available.length && { published_metrics: available }),
    sources: selected.map(({ table, source_id }) => ({ table, source_id })) }
  const recovery = recoveryFor(actions, item?.id, beginChoice, acknowledged, begin, pending)
  const { last, active, unsaved, uncertain, changed, needsSelection } = recovery
  const blocked = checking || !index.data || recovery.blocked
  const changeConsent = (next: Data) => {
    if (!item) setAcknowledged('')
    choose(next); shareData(false); shareResults(false)
  }
  const show = (next?: Data, preserveText = false) => {
    set(next)
    invalidate(false)
    pickBegin('')
    setAcknowledged('')
    if (!preserveText) edit('')
    remember(undefined)
    changeConsent(next?.id === item?.id ? { ...consent, approved: false } : {})
    if (next?.id !== item?.id) { select([]); setMetrics([]); setObservedOnly(false) }
    if ((next?.id || '') !== initial) {
      const query = new URLSearchParams(params)
      if (next) query.set('study', next.id)
      else query.delete('study')
      setParams(query, { replace: true })
    }
  }
  const run = (work: () => Promise<unknown>) => job.run(async () => {
    try { await work() } catch (error) {
      if (error instanceof ApiError && item) {
        if ([401, 403, 404].includes(error.status) ||
          ['snapshot_expired', 'masked_input', 'source_unavailable'].includes(error.code || '')) show()
        else if (error.status === 409 || ['trial_changed', 'trial_method', 'schema_changed'].includes(error.code || '')) {
          changeConsent({})
          invalidate(true)
        }
      }
      throw error
    }
  })
  const restore = (id: string) => run(async () => {
    show(id ? await read<Data>('/learning/' + encodeURIComponent(id)) : undefined, !!id && id === item?.id)
    if (id) { checkActions(true); reload() }
  })
  useEffect(() => {
    if (initial !== (item?.id || '')) void restore(initial)
  }, [initial])
  const revise = (release: string) => run(async () => {
    show(await send<Data>('/releases/' + release + '/revise', { refresh: latest }))
    reload()
  })
  const request = async (path: string, body: Data) => {
    if (checking || !index.data) throw new Error('请先读取最新操作记录。')
    const { attempt, payload } = nextAttempt(path, body, actions, recovery, pending)
    remember(attempt)
    setAcknowledged(''); pickBegin('')
    try {
      const result = await send<Data>(path, payload)
      return result.historical ? await read<Data>('/learning/' + encodeURIComponent(result.id)) : result
    } finally {
      checkActions(true)
      reload()
    }
  }
  const registration = item && registrationView(item)
  const step = studyStep(item, registration)
  const reviewing = step >= 2
  const notifyReview = useContext(DefinitionReviewContext)
  useEffect(() => {
    notifyReview?.(reviewing)
    return () => notifyReview?.(false)
  }, [notifyReview, reviewing])
  const current = item && JSON.stringify([item.id, item.revision, registration?.issue_id,
    registration?.version, registration?.receipt?.head, registration?.receipt?.registration_id])
  const register = (body: Data) => run(async () => {
    if (!item || !registration) return
    const path = '/learning/' + encodeURIComponent(item.id)
    if (body.packet_id) {
      try {
        const pending = await send<Data>(path + '/register-v2', body)
        show(pending, true)
        show(await send<Data>(path + '/trial', { revision: pending.revision, request_id: actionKey() }), true)
      } finally {
        checkActions(true)
        reload()
      }
    } else show(await request(path + '/answer', body), true)
  })
  const reuse = () => run(async () => {
    if (!item || !registration?.receipt?.registration_id || !item.progress?.reusable || uncertain || text) return
    show(await request('/learning/' + encodeURIComponent(item.id) + '/reuse', {
      revision: item.revision, registration_id: registration.receipt.registration_id,
    }))
  })
  const submit = () => run(async () => {
    const next = item ? await request('/learning/' + item.id + '/answer', {
      ...access, revision: item.revision, response: text, issue_id: item.progress?.issue_id || '',
    }) : await request('/learning', begin)
    show(next)
  })
  return <fieldset className="tg-stack tg-gov-study" disabled={job.busy} aria-busy={job.busy} aria-label="AI 业务学习">
    <div className="tg-section-card tg-gov-study-head">
      <div className="tg-line"><h2><Bot size={19} aria-hidden /> 从业务资料学习</h2>
        <select className="field" aria-label="继续建模" value={item?.id || ''} onChange={e => restore(e.target.value)}>
          <option value="">新建任务</option>
          {item && !tasks.some(t => t.id === item.id) &&
            <option value={item.id}>{item.proposal?.name || '待澄清'} · 第 {item.revision} 版</option>}
          {tasks.map(t => <option key={t.id} value={t.id}>{t.name} · 第 {t.revision} 版</option>)}
        </select>
        {item && <button className="btn" onClick={() => restore(item.id)}>读取最新进度</button>}
        <button className="btn" onClick={() => { setAcknowledged(''); checkActions(true); reload() }}>
          <RefreshCw size={14} aria-hidden />更新操作记录
        </button>
      </div>
      <LifecycleStepper label="AI 学习流程" steps={studySteps.map((label, i) => ({
        id: label, label, state: item && historical(item) ? 'upcoming' : i === step ? 'current'
          : i < step && (i !== 2 || registration?.status === 'confirmed') ? 'done' : 'upcoming',
      }))} />
    </div>
    <ErrorLine message={index.error || catalog.error || job.error} />
    <RecentActions actions={actions} latest={item ? last : actions[0]} restore={restore} />
    {checking && !index.error && <p role="status">正在读取操作记录…</p>}
    {active && <p className="tg-gov-banner" data-tone="caution" role="status">操作 {active.action} 正在处理，请稍后更新操作记录。</p>}
    {!checking && !active && !!unsaved.length && <BeginRecovery actions={unsaved} selected={beginChoice}
      select={id => { setAcknowledged(''); pickBegin(id) }} />}
    {!item && catalog.data?.releases.some((r: Data) => r.learned) && <details className="tg-details">
      <summary>修订已有业务定义</summary>
      <label><input type="checkbox" checked={latest} onChange={e => repin(e.target.checked)} />
        重新绑定同来源的最新批次（默认保留原快照）</label>
      <div className="tg-line">{catalog.data.releases.filter((r: Data) => r.learned && !r.paused)
        .map((r: Data) => <button className="btn" key={r.release_id}
          onClick={() => revise(r.release_id)}>修订 {r.name} · v{r.version}</button>)}</div>
    </details>}
    {!item && <SectionCard title="选择学习来源" icon={<Layers size={17} aria-hidden />}
      badge={<StatusPill tone={selected.length > 12 ? 'danger' : 'accent'}>已选 {selected.length} / 12 张表 · {available.length} 个指标</StatusPill>}>
      <Field label="业务日期所属时区（IANA，需使用已归期的日期列）">
        <input className="field" value={zone} onChange={e => { setAcknowledged(''); setMetrics([]); pickZone(e.target.value); changeConsent({ ...consent, approved: false }) }} /></Field>
      <label className="tg-pick"><input type="checkbox" checked={observedOnly}
        onChange={e => { setObservedOnly(e.target.checked); changeConsent({ ...consent, approved: false }) }} />
        只探索可见记录，保留所有未决项。本任务不能转为正式登记或送审。</label>
      {published.length > 0 && <fieldset className="tg-toggles">
        <legend>引用已发布指标（同一时区，可单独选择或与明细合用）</legend>
        {published.map(r => <label key={r.release_id}>
          <input type="checkbox" checked={available.includes(r.release_id)}
            disabled={available.length >= 32 && !available.includes(r.release_id)}
            onChange={e => {
              setMetrics(e.target.checked ? [...available, r.release_id] : available.filter(id => id !== r.release_id))
              changeConsent({ ...consent, approved: false })
            }} />
          {r.name} · v{r.version} · {r.trust_label}
        </label>)}
      </fieldset>}
      <fieldset className="tg-toggles"><legend>{observedOnly ? '选择本次探索的数据来源' : '选择明细和按日控制表或独立应报清单'}</legend>
        {tables.map(t => <label key={t.id}><input type="checkbox" checked={picked.includes(t.id)}
          onChange={e => {
            select(e.target.checked ? [...picked, t.id] : picked.filter(k => k !== t.id))
            changeConsent({ ...consent, approved: false })
          }} />
          {t.name} · {t.table}</label>)}
        {!tables.length && !published.length && <span>请先在数据目录接入只读表，或选择有已发布指标的时区。</span>}
      </fieldset>
    </SectionCard>}
    {item?.observed_only && <p className="tg-gov-banner" data-tone="caution">本任务只探索可见记录。待证事项仍然有效，结果不能送审或发布。</p>}
    {stale && <p className="tg-gov-banner" data-tone="caution" role="alert">版本或来源已变更，请先读取最新进度，核对内容后再继续。</p>}
    {item && !stale && <>
      <Progress item={item} />
      {uncertain && !checking && !active && <Recovery action={uncertain} checked={acknowledged === uncertain.action} setAcknowledged={setAcknowledged} />}
      {item.base && <div className="tg-gov-card tg-stack"><strong>修订 {item.base.name}</strong>
        <ExecutionSummary rule={item.base.rule} label={item.base.rule.meaning} />
        <Raw title="原批准规则及本地映射" data={item.base} /></div>}
      {item.lead && <p className="tg-gov-banner" data-tone="caution">调查待核问题，仅供追问　{item.lead}</p>}
      <details className="tg-details tg-gov-card"><summary>查阅原始材料与历次回答</summary>
        <ol className="tg-gov-timeline">
          <li><h3>原始材料</h3><p className="tg-gov-prose">{item.materials}</p></li>
          {item.answers?.map((a: Data) => <li key={a.action}>
            <h3>第 {a.revision} 版补充线索</h3>
            {a.scope && <p>适用范围　{a.scope}</p>}
            <p className="tg-gov-prose">{a.response}</p>
            <small>这条补充不会改写原文或代替登记签认。</small>
          </li>)}
        </ol>
      </details>
      {item.based_on && <p className="tg-note">复用自第 {item.based_on.signed_revision} 版登记。请重新核对期间、清单及口径。原登记撤回后，此任务须重新核实依据。</p>}
      {item.progress?.reusable && registration?.receipt?.registration_id && <div className="tg-line">
        <button className="btn" type="button" disabled={!!(blocked || uncertain || text)} onClick={reuse}>
          复用登记，新建任务
        </button>
        <span>沿用原材料和执行定义。新任务需要单独签认并试算。</span>
      </div>}
      {item.tables && <StudySources tables={item.tables} />}
      {item.proposal && <Proposal item={item} confirmed={registration?.status === 'confirmed'} />}
      {registration ? <LearnRegistration key={'register' + current} item={item} view={registration}
        blocked={blocked} submit={register} /> :
        <p className="tg-warn">缺少当前版本的登记信息。原记录仅供查阅，不能据此签认或送审。</p>}
      {item.proposal && <LearnTrial key={'trial' + current} item={item} review={review} run={run}
        blocked={blocked} uncertain={uncertain}
        manual={async (path, body) => show(await request(path, body), true)} />}
      <Raw title="模型、工具调用与证据位置" data={{ audit: item.audit, probes: item.probes, locations: item.locations }} />
      {!historical(item) && <p>以下自由补充仅用于提出新候选。文字不能代替签认、撤回或恢复登记。提交新材料后须按新版本重新核对。</p>}
    </>}
    {(!item || !historical(item)) && <SectionCard title={item ? '补充材料与授权' : '业务资料与模型授权'}
      icon={<ShieldCheck size={18} aria-hidden />}>
      <Field label={item ? '补充新材料（单独提交给模型）' : '业务资料与希望建立的概念'}>
        <textarea className="field" maxLength={item ? 6000 : 24000} value={text} rows={6}
          onChange={e => { if (!item) setAcknowledged(''); edit(e.target.value) }} />
      </Field>
      {!stale && <ModelChoice providers={providers} value={consent} change={changeConsent} learning />}
      {approved && <fieldset className="tg-stack tg-gov-card" onChange={() => { if (!item) setAcknowledged('') }}>
        <legend>另行授权本轮模型使用数据（可选）</legend>
        <label className="tg-pick"><input type="checkbox" checked={shareTrial} onChange={e => shareResults(e.target.checked)} />
          允许读取试算比较结论、失败类别与缺口数量，不含明细样件</label>
        <label className="tg-pick"><input type="checkbox" checked={shareValues} onChange={e => shareData(e.target.checked)} />
          允许只读探查所选表，读取有限实际取值、统计摘要与反例样件</label>
      </fieldset>}
      {!item && !active && !checking && uncertain && (changed ?
        <p className="tg-warn">输入已改变。请恢复本页上次提交的材料、时区、表和授权设置，再核对操作编号。</p> :
        <Recovery action={uncertain} begin checked={acknowledged === uncertain.action} setAcknowledged={setAcknowledged} />)}
      {needsSelection && !active && !checking && <p className="tg-warn">恢复相同输入时，请先选择具体的未明操作。</p>}
      <div className="tg-line">
        <button className="btn btn-primary" disabled={stale || blocked || !approved || !text.trim() || (!item &&
          (text.trim().length < 5 || (!selected.length && !available.length) || selected.length > 12 || !zone.trim()))}
          onClick={submit}>{item ? '提交新材料并继续学习' : uncertain ? '以新编号重新发起首次学习' : '开始学习'}</button>
        {item?.proposal_failed && !item.proposal && <button className="btn" type="button"
          disabled={stale || blocked || !approved || !!text || shareTrial || shareValues}
          onClick={() => run(async () => show(await request('/learning/' + item.id + '/answer',
            { consent, revision: item.revision, retry_format: true })))}>
          按原材料重试（使用本任务剩余额度，不共享试算及数据值）
        </button>}
        {!item && selected.length > 12 && <p className="tg-warn">一次最多选择 12 张表。</p>}
        {!item && text && text.trim().length < 5 && <p className="tg-warn">请至少填写 5 个字。</p>}
        {job.busy && <span role="status">正在处理本次请求…</span>}
      </div>
    </SectionCard>}
  </fieldset>
}

export function Compiled({ program }: {program: Data}) {
  const { rule, evidence } = program
  return <div className="tg-gov-card tg-stack"><strong><FileCheck2 size={15} aria-hidden /> 已编译的执行条件</strong>
    <ExecutionSummary rule={rule} label={rule.meaning} />
    <blockquote className="tg-gov-quote"><small>原文</small><bdi>{rule.quote}</bdi></blockquote>
    <p>送审说明　{evidence.basis}</p>
    <Types domains={program.domains} />
    {program.roster && <p>独立应报依据　{program.sources[program.roster.table].table} · 按 {program.roster.day} 与 {program.roster.keys.join('、')} 核对</p>}
    <Raw title="知识来源、逐项计入与试算依据" data={program} />
  </div>
}
