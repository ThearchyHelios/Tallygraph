import { useEffect, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { ChevronLeft } from 'lucide-react'
import {
  guidance, maintain, type Suggestion, ruleFields, type Trial, type TrialResult, type BusinessDefinition, type Changes, type Decision, type Draft,
  type AnswerOrigin, type DefinitionAnswer, type Edits, type Maintenance, type Preview, type WatchTrial,
} from '../../api/businessDefinitions'
import { RelatedLinks } from './RelatedUses'
import { ApiError } from '../../api/http'
import { DefinitionAssistant, AssistanceEvidence } from './DefinitionAssistant'
import { Spinner } from '../../components/ui'
import { useAtLeast, usePrincipal } from '../../store/auth'

const names: Edits = {...guidance, ...ruleFields}
const actions = {publish: '发布', submit: '提交建议', withdraw: '撤回', reject: '退回'}
const input = 'mt-1 block w-full rounded border bg-panel px-2.5 py-2 text-fg'
const author = (d: Decision) => (d.actor || '未署名') + (d.verified ? '' : '（未认证）')
const feedback = (e: unknown) => e instanceof ApiError && e.status >= 400 && e.status < 500
  ? e.message : '暂时无法确认结果，请重新打开口径并检查变更记录。'

function Difference({delta}: {delta: Changes}) {
  return <dl className="divide-y rounded border">
    {Object.entries(delta).map(([key, pair]) => (
      <div key={key} className="p-2">
        <dt className="font-medium">{names[key]}</dt>
        <dd className="grid gap-1 sm:grid-cols-2">
          <span className="text-dim">原来 · {pair.before || '未填写'}</span>
          <span className="font-medium text-[var(--accent)]">改为 · {pair.after || '未填写'}</span>
        </dd>
      </div>
    ))}
  </dl>
}

function Origin({source}: {source?: AnswerOrigin}) {
  return source && <p className="text-dim" data-answer-origin="">
    来自问数结果 · 计算版本 {source.edition} · {source.revision_number ? '说明修订 ' + source.revision_number : '原始说明'}
  </p>
}

function WatchEffect({effect, name}: {effect: WatchTrial; name?: string}) {
  return <div className="space-y-1 rounded border p-3" data-watch-effect="" role="status">
    <p className="font-semibold">{name || '历史提醒试算'} · 版本 {effect.version} · {effect.start} 至 {effect.end}</p>
    <p>按当前数据模拟，跟踪 {effect.subjects} 个对象。每个对象每期算一次，可比较 {effect.comparable} 次，无法判断 {effect.excluded} 次。</p>
    {!effect.comparable ? <p>没有可比较的读数。请补齐数据并确认历史基准。</p> :
      ([['新增触发', effect.added], ['不再触发', effect.removed]] as const).map(([label, periods]) =>
        <p key={label}>{label} {periods.length} 次{periods.length > 0 && ' · ' + [...new Set(periods)].join('、')}</p>)}
    <p className="text-dim">仅模拟当前跟踪范围和触发条件。缺数或基准不足已排除。此处不执行独立复算，不发送通知，也不会自动更新提醒。</p>
  </div>
}

function TrialEvidence({trial}: {trial: TrialResult}) {
  return <div data-trial="" className="space-y-1 rounded bg-accent-soft p-3">
    {[trial, ...trial.samples ?? []].map((row, i) => <LedgerRow key={i} trial={row}/>)}
    <p>核对只覆盖上述样本。发布后新查询会使用新规则，历史回答保留原值。</p>
  </div>
}

function LedgerRow({trial}: {trial: TrialResult}) {
  const difference = Number(trial.new_value) - Number(trial.previous_value)
  const change = difference.toLocaleString('zh-CN', {maximumSignificantDigits: 15, signDisplay: 'exceptZero'})
  return <div className="space-y-1 py-1">
    <p className="font-medium">试算与台账一致 · {trial.date_from ? trial.date_from + ' 至 ' + trial.date_to : '不限定日期'}</p>
    <p>原值 {trial.previous_value} · 新值 {trial.new_value} · 差额 {change} · 台账 {trial.expected_value}</p>
  </div>
}

export function Impact({impact}: Pick<Preview, 'impact'>) {
  if (impact.scope === 'metric') return <p>关联监测 {impact.watches} 项、归因方案 {impact.plans} 项、其他指标 {impact.metrics} 项，另有 {impact.pinned} 处固定版本引用。</p>
  if (impact.scope === 'workflow') return <p>所在工作流版本共关联 {impact.answers} 次回答、{impact.exports} 次导出、{impact.schedules} 个定时任务、{impact.apps} 个应用。统计范围包含同版本的其他口径。{impact.truncated && '仅显示部分记录。'}</p>
  return <p>你的权限仅可核对这份口径，其他关联资产的使用情况请联系维护者。</p>
}

export function DefinitionMaintenance({initial, sourceIds, onBack, answer}: {
  initial: BusinessDefinition; sourceIds: string[]; onBack: (ref: string) => void; answer?: DefinitionAnswer
}) {
  const [ref, setRef] = useState(initial.ref)
  const principal = usePrincipal()
  const canSuggest = useAtLeast('builder') || principal?.user_can_chat
  const [state, setState] = useState<Maintenance>()
  const [edits, setEdits] = useState<Edits>({})
  const {state: incoming} = useLocation()
  const [message, setMessage] = useState(() => !answer && incoming?.definitionRef === initial.ref &&
    typeof incoming?.requirement === 'string' ? incoming.requirement : '')
  const [suggestion, receive] = useState<Suggestion>()
  const [previous, setPrevious] = useState<Record<string, string | undefined>>({})
  const adopted = Object.keys(previous)
  const [trial, setTrial] = useState<Trial>({expected_value: ''})
  const [samples, setSamples] = useState<Trial[]>([])
  const [reason, setReason] = useState('')
  const [review, setReview] = useState<{draft: Draft; result: Preview}>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [reload, setReload] = useState(0)
  useEffect(() => {
    let active = true
    maintain<Maintenance>(ref, sourceIds, 'state').then(data => {
      if (active) setState(data)
    }).catch(e => { if (active) setError(feedback(e)) })
    return () => { active = false }
  }, [sourceIds, ref, reload])

  async function perform(action: string, draft: Draft, success = '') {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      if (action === 'preview') {
        setReview({draft, result: await maintain<Preview>(ref, sourceIds, action, draft)})
      } else {
        const saved = await maintain<{ref: string}>(ref, sourceIds, action, draft)
        setRef(saved.ref)
        setState(undefined)
        setReload(i => i + 1)
        setReview(undefined)
        setEdits({})
        setMessage('')
        receive(undefined)
        setPrevious({})
        setTrial({expected_value: ''})
        setSamples([])
        setReason('')
        setNotice(success)
      }
    } catch (e) {
      if (action === 'preview' && draft.simulate_watch_id) setReview(undefined)
      setError(feedback(e))
    }
    finally { setBusy(false) }
  }
  const current = state?.current
  const rules = Object.keys(state?.options ?? {})
  const changingRules = rules.some(key => key in edits)
  const prior = state?.history.find(d => d.trial?.date_from)?.trial
  const checks = {trial, ...(samples.length ? {samples} : {})}
  const undo = (id: string) => perform('preview', {restore_id: id, reason,
    ...(state?.history.find(d => d.id === id)?.trial ? checks : {})})
  const update = (key: string, value: string) => {
    const next = {...edits, [key]: value}
    if (state?.options[key]?.some(o => o.value === value && o.current)) delete next[key]
    setEdits(next)
  }
  const adopt = (key: string) => {
    if (!suggestion) return
    setPrevious({...previous, [key]: edits[key]})
    update(key, suggestion.changes[key])
  }
  const discard = () => {
    const next = {...edits}
    for (const [key, old] of Object.entries(previous)) {
      if (old === undefined) delete next[key]
      else next[key] = old
    }
    setEdits(next)
    setPrevious({})
    receive(undefined)
  }
  return <section className="min-w-0 space-y-3 break-words text-xs leading-relaxed" data-maintenance="">
    <div className="flex flex-wrap items-center gap-2">
      <button className="btn btn-xs" type="button" disabled={busy} onClick={() => onBack(ref)}>
        <ChevronLeft size={13}/>返回说明
      </button>
      <h3 className="font-semibold">{[initial.name, initial.caption].filter(Boolean).join(' · ')}</h3>
    </div>
    {notice && <p role="status" className="rounded bg-accent-soft p-2">{notice}</p>}
    {!state && !error && <Spinner size={14}/>}
    {state && current && (
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        <div className="rounded bg-soft p-3">
          <p className="font-medium">当前计算版本 {current.edition} · {current.calculation || '计算方式待确认'} · {current.inclusion || '计入范围待确认'}</p>
          <p>{[current.subject, current.date_basis, current.grain, current.unit].filter(Boolean).join(' · ')}</p>
          <p className="mt-1 text-dim">业务说明供查阅和对比。请核实它与上面的规则一致。填写负责人不会授予权限。</p>
        </div>
        {review ? <div className="space-y-3" data-review="">
          <h4 className="font-semibold">{review.draft.restore_id ? '核对撤销内容' : '核对修改内容'}</h4>
          <Origin source={review.result.answer_origin}/>
          <Difference delta={review.result.delta}/>
          <AssistanceEvidence source={review.result.ai}/>
          <p>修改原因 · {review.result.reason}</p>
          <div data-change-policy="" className="space-y-1 rounded bg-soft p-3">
            <h4 className="font-semibold">{review.result.change_policy.title}</h4>
            <p>{review.result.change_policy.consequence}</p>
            <Impact impact={review.result.impact}/>
            {review.result.change_policy.recalculates && <ol className="list-decimal space-y-1 pl-5">
              {review.result.change_policy.actions.map(action => <li key={action}>{action}</li>)}
            </ol>}
            <RelatedLinks item={{...current, impact: review.result.impact, related: review.result.related}}/>
          </div>
          {state.can_publish && review.result.trial?.date_from && review.result.related?.watches.some(w => w.active_edition) &&
            <div className="space-y-2">
              <p>选择一项已绑定版本的提醒，用新旧口径分别试算最早到最晚台账日期之间的完整周期。</p>
              <div className="flex flex-wrap gap-2">
                {review.result.related.watches.filter(w => w.active_edition).map(w =>
                  <button key={w.id} className="btn btn-sm h-auto whitespace-normal" type="button"
                    aria-pressed={review.draft.simulate_watch_id === w.id}
                    onClick={() => perform('preview', {...review.draft, simulate_watch_id: w.id})}>试算提醒 · {w.name}</button>)}
              </div>
              {review.result.watch_trial && <WatchEffect effect={review.result.watch_trial}
                name={review.result.related.watches.find(w => w.id === review.draft.simulate_watch_id)?.name}/>}
            </div>}
          {review.result.trial ? <TrialEvidence trial={review.result.trial}/> :
            <p>本次只改业务说明，历史回答保留原文。{!state.can_publish && '须由负责人审核后才会生效。'}</p>}
          <div className="flex gap-2">
            <button className="btn btn-sm" type="button" onClick={() => {setReview(undefined); setError('')}}>返回编辑</button>
            <button className="btn btn-sm btn-primary" type="button"
              onClick={() => perform(state.can_publish ? 'publish' : 'submit',
                {...review.draft, receipt: review.result.receipt},
                state.can_publish ? (review.draft.restore_id ? '已撤销并保留历史记录' : '已发布新修订') : '建议已提交，等待负责人审核')}>
              {state.can_publish ? (review.draft.restore_id ? '确认撤销' : '确认发布') : '确认提交建议'}
            </button>
          </div>
        </div> : <>
          {state.pending.map(d => <div key={d.id} className="space-y-2 rounded border p-3" data-proposal="">
            <h4 className="font-medium">待审核 · {author(d)} · {d.reason}</h4>
            <Origin source={d.answer_origin}/>
            {d.delta && <Difference delta={d.delta}/>}
            <AssistanceEvidence source={d.ai}/>
            {d.stale && <p>提交后口径已更新，旧建议不能直接发布。请撤回或退回，按当前口径重新提交。</p>}
            <div className="flex flex-wrap gap-2">
              {d.mine && <button type="button" className="btn btn-xs" onClick={() => perform('withdraw', {proposal_id: d.id}, '建议已撤回')}>撤回建议</button>}
              {state.can_publish && <>
                {!d.stale && <button className="btn btn-xs" type="button" onClick={() => perform('preview', {proposal_id: d.id})}>审核建议</button>}
                <button className="btn btn-xs" type="button" disabled={!reason.trim()} onClick={() => perform('reject', {proposal_id: d.id, reason}, '建议已退回')}>按下方原因退回</button>
              </>}
            </div>
          </div>)}
          {canSuggest && <DefinitionAssistant state={state} sourceIds={sourceIds} suggestion={suggestion} message={message} setMessage={setMessage}
            receive={receive} adopted={adopted} adopt={adopt} discard={discard} setBusy={setBusy}/>}
          <p className="font-semibold">{state.can_publish ? '维护业务说明' : '提出修改建议'}</p>
          <div className="grid gap-3 sm:grid-cols-2">
            {(Object.keys(guidance) as (keyof typeof guidance)[]).map(k => (
              <label key={k}>{guidance[k]}
                <textarea aria-label={guidance[k]} className={input} rows={2} maxLength={k === 'owner' ? 80 : 500}
                  value={edits[k] ?? current[k] ?? ''} onChange={e => update(k, e.target.value)}/>
              </label>
            ))}
          </div>
          <p className="text-dim">清空已补充的说明可恢复原文。请勿填写个人信息、密钥或技术表达式。</p>
          {!!rules.length ? <div className="space-y-2 rounded border p-3">
            <h4 className="font-medium">调整计算规则</h4>
            <p className="text-dim">修改规则会改变后续取数，请同步核对上面的用途和示例。沿用当前规则时无需填写台账。</p>
            <div className="grid gap-2 sm:grid-cols-2">
              {rules.map(k => {
                const options = state.options[k]
                return <label key={k}>{names[k]}
                  <select className={input} aria-label={names[k]} value={edits[k] ?? options.find(o => o.current)?.value}
                    onChange={e => update(k, e.target.value)}>
                    {options.map(o => <option key={o.value} value={o.value}>{o.label}{o.current && '（当前）'}</option>)}
                  </select>
                </label>
              })}
            </div>
            {(changingRules || state.history.some(d => d.can_restore && d.trial)) && <>
              {changingRules && <p>未重新填写的场景、示例和补充用途将随旧规则归档，负责人保留。请核对原始说明是否仍适用。</p>}
              <p>修改或撤销计算规则前，请从独立业务台账填写目标规则下的数值。核对不一致不能发布。</p>
              {[trial, ...samples].map((row, index) => {
                const edit = (changes: Partial<Trial>) => index === 0 ? setTrial({...trial, ...changes}) :
                  setSamples(prev => prev.map((v, i) => i === index - 1 ? {...v, ...changes} : v))
                return <div key={index} data-ledger-row="" className="grid gap-2 sm:grid-cols-3">
                {state.dated && <>
                  <label>核对开始日期<input className={input} type="date" value={row.date_from ?? ''}
                    onChange={e => edit({date_from: e.target.value})}/></label>
                  <label>核对结束日期<input className={input} type="date" value={row.date_to ?? ''}
                    onChange={e => edit({date_to: e.target.value})}/></label>
                </>}
                <label>台账核对值<input className={input} inputMode="decimal" value={row.expected_value}
                  onChange={e => edit({expected_value: e.target.value})}/></label>
                {index > 0 && <button className="btn btn-xs" type="button"
                  onClick={() => setSamples(samples.filter((_, i) => i !== index - 1))}>移除第 {index + 1} 份台账</button>}
              </div>})}
              {state.dated && <div className="flex flex-wrap gap-2">
                <button type="button" className="btn btn-xs" disabled={samples.length >= 11}
                  onClick={() => setSamples([...samples, {expected_value: ''}])}>添加核对期间</button>
                {prior && !samples.length && !trial.date_from && !trial.date_to && !trial.expected_value &&
                  <button type="button" className="btn btn-xs" onClick={() => {
                    const [first, ...rest] = [prior, ...prior.samples ?? []].map(({date_from, date_to}) =>
                      ({date_from, date_to, expected_value: ''}))
                    setTrial(first)
                    setSamples(rest)
                  }}>沿用上次核对日期</button>}
              </div>}
            </>}
          </div> : <p className="text-dim">此处仅支持说明维护。要改取数规则，请联系指标维护者或从原建模、工作流发布入口核对。</p>}
          <label className="block">修改、退回或撤销原因
            <input className={input} value={reason} maxLength={500} onChange={e => setReason(e.target.value)}/>
          </label>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn btn-primary btn-sm" disabled={!reason.trim()}
              onClick={() => perform('preview', {changes: edits, reason, ...(changingRules ? checks : {}),
                ...(answer && ref === initial.ref ? {answer} : {}),
                ...(adopted.length ? {adopted, suggestion_id: suggestion?.suggestion_id} : {})})}>{changingRules ? '试算并预览' : '预览修改'}</button>
            {state.restore_id && <button type="button" className="btn btn-sm" disabled={!reason.trim()}
              onClick={() => undo(state.restore_id)}>预览撤销上次发布</button>}
          </div>
          <div data-history="" className="divide-y">
            <h4 className="py-1 font-medium">变更记录 · {state.history.length}</h4>
            {state.history.map(d => <details key={d.id} className="py-1.5">
              <summary className="cursor-pointer">{actions[d.action]}{d.number && '修订 ' + d.number}{d.restore_id && '（撤销）'} · {author(d)} · {new Date(d.at).toLocaleString()} · {d.reason}</summary>
              <Origin source={d.answer_origin}/>
              {d.change_policy && <p>{d.change_policy.consequence}</p>}
              {d.delta && <Difference delta={d.delta}/>}
            <AssistanceEvidence source={d.ai}/>
              {d.blocked && <p>{d.blocked}</p>}
              {d.trial && <TrialEvidence trial={d.trial}/>}
              {d.watch_trial && <WatchEffect effect={d.watch_trial}/>}
              {d.can_restore && d.id !== state.restore_id && (
                <button type="button" className="btn btn-xs mt-2" disabled={!reason.trim()}
                  onClick={() => undo(d.id)}>
                  预览撤销修订 {d.number} · 先在上方填写原因
                </button>
              )}
            </details>)}
          </div>
        </>}
      </fieldset>
    )}
    {busy && <Spinner size={14}/>}
    {error && <p role="alert">{error}</p>}
  </section>
}
