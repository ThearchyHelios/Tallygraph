import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { ArrowRight, Clock3, MessageSquareText, Search } from 'lucide-react'
import { useAuth, usePrincipal } from '../../store/auth'
import { ApiError } from '../../api/http'
import { actionKey, send, short, useJob, useRemote, type Data, type Plan, type Release, type Result } from './api'
import { ErrorLine, Field, Raw } from './common'
import { LifecycleStepper, StatusPill } from './ui/primitives'
import {
  account, available, contextKey, current, decisionBody, executionBody, executionFields, hasPath, readPreview, reviewedRequest,
  type Pending, type Planned, type Preview, type Question, type QuestionContext, type SegmentId,
} from './AskReview'

type Props = { releases: Release[]; onDone: (result: Result) => void }
type Input = Props & QuestionContext

export function Ask({ releases, onDone }: Props) {
  const state = useLocation().state as { question?: string; scope?: { name: string; id: string }[] } | null
  const scope = state?.scope || []
  return <SemanticQuestion initial={state?.question} scope={scope.map(s => s.id)} names={scope.map(s => s.name)}
    releases={releases} onDone={onDone} />
}

export function SemanticQuestion(props: Input) {
  const principal = usePrincipal()
  const actor = account(principal)
  const location = useLocation()
  const key = contextKey(actor, location.key, props)
  return <section className="tg-panel tg-stack tg-ask">
    <h2><MessageSquareText size={18} aria-hidden /> {props.previous ? '沿用这次问数的条件追问' : '用已发布的业务定义问数'}</h2>
    {actor ? <QuestionForm key={key} {...props} actor={actor} username={principal!.username!} /> :
      <p role="status" className="tg-warn">请先登录。问数和复核须由同一登录账号完成。</p>}
  </section>
}

const literal = { whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' } as const

function Value({ value }: { value: unknown }) {
  if (value === null) return <>未指定</>
  if (Array.isArray(value) && !value.length) return <>空列表</>
  if (typeof value === 'string') return <span style={literal}>{value || '（空字符串）'}</span>
  return <code style={literal}>{JSON.stringify(value, null, 2)}</code>
}

function Meaning({ preview }: { preview: Preview }) {
  return <div className="tg-stack tg-meaning">
    <h3>核对最终执行条件</h3>
    <div className="tg-note">
      {preview.summary.map((line, i) => <p key={i} style={literal}>{line}</p>)}
    </div>
    <dl className="tg-grid-list">
      {Object.entries(executionFields).map(([field, label]) => <Fragment key={field}>
        <dt>{label}</dt>
        <dd><Value value={preview.execution[field as keyof typeof executionFields]} /></dd>
      </Fragment>)}
    </dl>
    <p>请核对期间、每个条件作用的输入、继承和自动选择的内容。组合条件中，all 表示同时满足，any 表示至少满足一项，not 对其包含的整组条件取反。若遗漏或误读了限制，请拒绝并修改问题。</p>
  </div>
}

function Confirm({ pending, name, decide }: {
  pending: Pending
  name: string
  decide: (choice: 'accept' | 'reject', ids: Set<SegmentId>, whole: boolean) => void
}) {
  const [ids, mark] = useState(new Set<SegmentId>())
  const [whole, affirm] = useState(false)
  const { preview } = pending
  const all = preview.segments.every(s => ids.has(s.id))
  return <fieldset className="tg-stack tg-confirm">
    <legend>逐段核对用途 <span role="status">
      <StatusPill tone={all ? 'good' : 'accent'}>已核对 {ids.size} / {preview.segments.length} 段</StatusPill>
    </span></legend>
    <div className="tg-note">
      <p style={literal}>{preview.text}</p>
      <p className="tg-meta">{name}（{preview.release_id}） · 第 {preview.version} 版 · {preview.learned ? '学习定义' : '手工定义'} ·
        日期依据 {preview.today}（{preview.zone}） · 待本人复核</p>
    </div>
    <ol className="tg-segments">
      {preview.segments.map((segment, i) => <li className="tg-segment" key={segment.id}>
        <h3 className="tg-line">第 {i + 1} 段 <mark style={literal}>{segment.quote}</mark></h3>
        <dl>
          <div><dt>用途</dt><dd style={literal}>{segment.use}</dd></div>
          <div><dt>含义</dt><dd><Value value={segment.meaning} /></dd></div>
          <div><dt>作用位置</dt><dd><Value value={segment.destination} /></dd></div>
        </dl>
        <label className="tg-pick"><input type="checkbox" checked={ids.has(segment.id)} onChange={e => {
          const next = new Set(ids)
          if (e.target.checked) next.add(segment.id)
          else next.delete(segment.id)
          mark(next)
          affirm(false)
        }} />我已核对第 {i + 1} 段的用途与含义</label>
      </li>)}
    </ol>
    <Meaning preview={preview} />
    <label className="tg-pick"><input type="checkbox" disabled={!all} checked={whole}
      onChange={e => affirm(e.target.checked)} />我已逐项核对完整执行条件，确认没有遗漏或误读我的限制。</label>
    <div className="tg-action-bar">
      <button type="button" className="btn btn-primary" disabled={!all || !whole}
        onClick={() => decide('accept', ids, whole)}>确认并生成计划</button>
      <button type="button" className="btn" onClick={() => decide('reject', ids, whole)}>拒绝本次提议</button>
    </div>
  </fieldset>
}

function PlannedQuery({ reviewed, execute }: { reviewed: Planned; execute: () => void }) {
  const { preview, plan } = reviewed
  const partial = plan.status === 'partial'
  const executable = hasPath(plan)
  return <div className="tg-stack tg-reviewed">
    <div className="tg-line">
      <h3>本次复核后的查询计划</h3>
      <StatusPill tone={!executable ? 'danger' : partial ? 'caution' : 'good'}>
        {!executable ? '路径受限' : partial ? '部分材料不足' : '可执行'}
      </StatusPill>
    </div>
    <div className="tg-note">{preview.summary.map((line, i) => <p key={i} style={literal}>{line}</p>)}</div>
    <Raw title="核对复核后的请求与来源计划" data={{ request: reviewed.request,
      selected: plan.selected, windows: plan.windows, needs: plan.needs, choices: plan.choices }} />
    {partial && <p className="tg-warn">部分材料不足。请核对来源计划，决定是否只取可用部分。</p>}
    {plan.choices.flatMap(c => c.checks?.filter((v: Data) => v.state === 'violated')
      .map((v: Data, i: number) => <p key={c.key + i} className="tg-warn">{v.message}</p>))}
    {executable ? <div className="tg-action-bar">
      <span className="tg-meta">计划 {short(plan.plan_id)} · 执行路径 {plan.selected}</span>
      <button type="button" className="btn btn-primary" onClick={execute}>
        {partial ? '接受上述限制并取可用部分' : '按复核后的请求执行计算'}<ArrowRight size={15} aria-hidden />
      </button>
    </div> :
      <p className="tg-warn">本次计划没有可执行的路径。</p>}
  </div>
}

const expired = '本次复核已失效。请核对账号、日期和授权后重新发起。'

function QuestionForm({ releases, previous, initial = '', initialRelease = '', scope = [], names, onDone,
  actor, username }: Input & { actor: string; username: string }) {
  const [text, edit] = useState(initial)
  const [selected, select] = useState(initialRelease)
  const [provider, choose] = useState('')
  const [approved, approve] = useState(false)
  const [review, show] = useState<Pending | Planned>()
  const [notice, inform] = useState('')
  const generation = useRef(0)
  const job = useJob()
  const models = useRemote<Data>('/models')
  const providers: Data[] = models.data?.providers || []
  const matches = providers.filter(p => provider && p.id === provider)
  const model = matches.length === 1 ? matches[0] : undefined
  const choices = releases.filter(available)
  const reset = useCallback((message = '') => {
    generation.current++
    show(undefined)
    approve(false)
    inform(message)
  }, [])

  useLayoutEffect(() => () => { generation.current++ }, [])
  useEffect(() => {
    if (!approved) return
    const id = generation.current
    let timer: number
    const check = () => {
      window.clearTimeout(timer)
      if (!review || id !== generation.current) return
      if (!current(review)) reset(expired)
      else timer = window.setTimeout(check, Math.min(60000, review.expires - Date.now()))
    }
    const resume = async () => {
      check()
      if (document.hidden || id !== generation.current) return
      const me = await useAuth.getState().load()
      if (id === generation.current && account(me) !== actor) reset(expired)
    }
    const leave = () => reset(expired)
    check()
    window.addEventListener('pagehide', leave)
    window.addEventListener('focus', resume)
    document.addEventListener('visibilitychange', resume)
    return () => {
      window.clearTimeout(timer)
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('focus', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [actor, approved, review, reset])

  // Check the live session before transmission. Never advance an old response
  // after a refresh, logout, navigation, time change or edit.
  const run = (work: (guard: () => void) => Promise<void>) => job.run(async () => {
    const id = generation.current
    const guard = () => {
      if (id !== generation.current || account(useAuth.getState().me) !== actor ||
          (review && !current(review))) throw new Error(expired)
    }
    try {
      guard()
      if (account(await useAuth.getState().load()) !== actor) throw new Error(expired)
      guard()
      await work(guard)
    } catch (error) {
      if (id !== generation.current) return
      // Failed operations are never replayed. Do not surface raw confirmation payloads.
      reset(error instanceof ApiError && error.status === 0
        ? '请求结果未明，请先核对记录。页面不会自动重试。'
        : '未能核对本次请求，原预览已清空。请检查输入、版本、授权和有效期后重新发起。')
    }
  })

  const canStart = !review && !!text.trim() && Array.from(text).length <= 1000 &&
    !!choices.length && (!selected || choices.some(r => r.release_id === selected)) &&
    !!model?.host && !!model.destination && approved
  const start = () => run(async guard => {
    if (!canStart || !model) return
    inform('')
    const original: Question = {
      text, release_id: selected || null, ...(previous ? { previous } : {}), source_ids: [...scope],
      consent: { provider: model.id, destination: model.destination, approved: true },
    }
    const sentAt = Date.now()
    const response = await send<Data>('/understand', original)
    guard()
    if (typeof response.question === 'string' && response.question) {
      reset(response.question + ' 请补充问题并重新核对。')
      return
    }
    show(readPreview(response, original, choices, sentAt))
  })

  const decide = (choice: 'accept' | 'reject', ids: Set<SegmentId>, whole: boolean) => run(async guard => {
    if (review?.stage !== 'pending') return
    const response = await send<Data>('/understand', decisionBody(review, choice, ids, whole))
    guard()
    if (choice === 'reject') {
      reset(response.rejected === true ? '已拒绝本次提议。如需继续，请重新发起。' : expired)
      return
    }
    const request = reviewedRequest(response, review)
    if (account(await useAuth.getState().load()) !== actor) throw new Error(expired)
    guard()
    const plan = await send<Plan>('/plan', request)
    guard()
    if (!plan?.plan_id || !['blocked', 'partial', 'ready'].includes(plan.status) ||
        !Array.isArray(plan.choices) || plan.choices.some(c => !c || !Array.isArray(c.checks)))
      throw new Error(expired)
    show({ stage: 'planned', preview: review.preview, expires: review.expires, day: review.day,
      request, plan, key: actionKey() })
  })

  const execute = () => run(async guard => {
    if (review?.stage !== 'planned') return
    const result = await send<Result>('/execute', executionBody(review))
    guard()
    reset()
    onDone(result)
  })

  return <fieldset className="tg-stack" disabled={job.busy} aria-busy={job.busy}>
    <LifecycleStepper label="问数进度" steps={[
      { id: 'question', label: '提问与模型授权', state: review ? 'done' : 'current' },
      { id: 'review', label: '逐段语义核对', state: !review ? 'upcoming' : review.stage === 'pending' ? 'current' : 'done' },
      { id: 'plan', label: '复核计划并执行', state: review?.stage === 'planned' ? 'current' : 'upcoming' },
    ]} />
    {previous && <p>沿用记录 <code>{previous}</code> · {releases[0]?.name}，请复核继承的期间和限制。</p>}
    <Field label="业务问题"><textarea className="field" rows={3} value={text} maxLength={1000}
      placeholder="写明要看的指标、时间范围和比较对象"
      onChange={e => { reset(); edit(e.target.value) }} /></Field>
    <div className="tg-ask-options">
      {!previous && <Field label="正式发布"><select className="field" value={selected}
        onChange={e => { reset(); select(e.target.value) }}>
        <option value="">在授权目录中自动匹配</option>
        {choices.map(r => <option key={r.release_id} value={r.release_id}>
          {r.name} · {r.learned ? '学习定义' : '手工定义'} · v{r.version}</option>)}
      </select></Field>}
      <Field label="允许使用的模型"><select className="field" value={provider}
        onChange={e => { reset(); choose(e.target.value) }}>
        <option value="">{providers.length ? '选择接入' : '请先在设置中启用真实模型'}</option>
        {providers.map(p => <option key={p.id} value={p.id}>{p.name} · {p.model} · {p.host}</option>)}
      </select></Field>
    </div>
    {(!choices.length || selected && !choices.some(r => r.release_id === selected)) &&
      <p className="tg-warn">当前定义不可用于问数，请刷新目录或重新选择。</p>}
    <p className="tg-meta">当前账号　{username}　来源范围　{scope.length
      ? scope.map((id, i) => names?.[i] ? names[i] + '（' + id + '）' : id).join('、')
      : previous ? '沿用原记录，由服务端复核' : '当前授权目录'}</p>
    {model && <label className="tg-pick"><input type="checkbox" checked={approved}
      onChange={e => { reset(); approve(e.target.checked) }} />
      我有权将本次问题、授权目录{previous && '和追问所需的原记录条件'}交给 {model.host} 提出候选。由我本人复核。</label>}
    <ErrorLine message={models.error || job.error} />
    {notice && <p role="status" className="tg-warn" style={literal}>{notice}</p>}
    {!review && <div><button className="btn btn-primary" type="button" disabled={!canStart} onClick={start}>
      <Search size={14} aria-hidden /> 核对问题和计算范围</button></div>}
    {review && <>
      <p className="tg-meta"><Clock3 size={14} aria-hidden /> 本次有效至 {new Date(review.expires).toLocaleString('zh-CN')}（本机时间）</p>
      {review.stage === 'pending' ? <Confirm pending={review}
        name={choices.find(r => r.release_id === review.preview.release_id)!.name} decide={decide} /> :
        <PlannedQuery reviewed={review} execute={execute} />}
    </>}
    {job.busy && <span role="status">正在处理…</span>}
  </fieldset>
}
