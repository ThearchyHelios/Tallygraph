import { useEffect, useState } from 'react'
import { ChevronLeft } from 'lucide-react'
import {
  guidance, maintain, type BusinessDefinition, type Changes, type Decision, type Draft,
  type Edits, type Maintenance, type Preview,
} from '../../api/businessDefinitions'
import { ApiError } from '../../api/http'
import { Spinner } from '../../components/ui'

const names: Edits = guidance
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

function Impact({impact}: Pick<Preview, 'impact'>) {
  if (impact.scope === 'metric') return <p>关联监测 {impact.watches} 项、归因方案 {impact.plans} 项、其他指标 {impact.metrics} 项，另有 {impact.pinned} 处固定版本引用。</p>
  if (impact.scope === 'workflow') return <p>所在工作流版本共关联 {impact.answers} 次回答、{impact.exports} 次导出、{impact.schedules} 个定时任务、{impact.apps} 个应用。统计范围包含同版本的其他口径。{impact.truncated && '仅显示部分记录。'}</p>
  return <p>你的权限仅可核对这份口径，其他关联资产的使用情况请联系维护者。</p>
}

export function DefinitionMaintenance({initial, sourceIds, onBack}: {
  initial: BusinessDefinition; sourceIds: string[]; onBack: (ref: string) => void
}) {
  const [ref, setRef] = useState(initial.ref)
  const [state, setState] = useState<Maintenance>()
  const [edits, setEdits] = useState<Edits>({})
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

  async function perform(action: string, draft: Draft, message = '') {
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
        setReason('')
        setNotice(message)
      }
    } catch (e) { setError(feedback(e)) }
    finally { setBusy(false) }
  }
  const current = state?.current
  return <section className="min-w-0 space-y-3 break-words text-xs leading-relaxed" data-maintenance="">
    <div className="flex flex-wrap items-center gap-2">
      <button className="btn btn-xs" type="button" disabled={busy} onClick={() => onBack(ref)}>
        <ChevronLeft size={13}/>返回说明
      </button>
      <h3 className="font-semibold">{initial.name} · {initial.caption}</h3>
    </div>
    {notice && <p role="status" className="rounded bg-accent-soft p-2">{notice}</p>}
    {!state && !error && <Spinner size={14}/>}
    {state && current && (
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        <div className="rounded bg-soft p-3">
          <p className="font-medium">当前计算版本 {current.edition} · {current.calculation} · {current.inclusion || '计入范围待确认'}</p>
          <p>{[current.subject, current.date_basis, current.grain, current.unit].filter(Boolean).join(' · ')}</p>
          <p className="mt-1 text-dim">业务说明供查阅和对比。请核实它与上面的规则一致。填写负责人不会授予权限。</p>
        </div>
        {review ? <div className="space-y-3" data-review="">
          <h4 className="font-semibold">{review.draft.restore_id ? '核对撤销内容' : '核对修改内容'}</h4>
          <Difference delta={review.result.delta}/>
          <p>修改原因 · {review.result.reason}</p>
          <Impact impact={review.result.impact}/>
          <p>本次只改业务说明，不改变取数结果，也不会重写历史回答。{!state.can_publish && '须由负责人审核后才会生效。'}</p>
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
            {d.delta && <Difference delta={d.delta}/>}
            <div className="flex flex-wrap gap-2">
              {d.mine && <button type="button" className="btn btn-xs" onClick={() => perform('withdraw', {proposal_id: d.id}, '建议已撤回')}>撤回建议</button>}
              {state.can_publish && <>
                <button className="btn btn-xs" type="button" onClick={() => perform('preview', {proposal_id: d.id})}>审核建议</button>
                <button className="btn btn-xs" type="button" disabled={!reason.trim()} onClick={() => perform('reject', {proposal_id: d.id, reason}, '建议已退回')}>按下方原因退回</button>
              </>}
            </div>
          </div>)}
          <p className="font-semibold">{state.can_publish ? '维护业务说明' : '提出修改建议'}</p>
          <div className="grid gap-3 sm:grid-cols-2">
            {(Object.keys(guidance) as (keyof typeof guidance)[]).map(k => (
              <label key={k}>{guidance[k]}
                <textarea aria-label={guidance[k]} className={input} rows={2} maxLength={k === 'owner' ? 80 : 500}
                  value={edits[k] ?? current[k] ?? ''} onChange={e => setEdits({...edits, [k]: e.target.value})}/>
              </label>
            ))}
          </div>
          <p className="text-dim">清空已补充的说明可恢复原文。请勿填写个人信息、密钥或技术表达式。</p>
          <label className="block">修改、退回或撤销原因
            <input className={input} value={reason} maxLength={500} onChange={e => setReason(e.target.value)}/>
          </label>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn btn-primary btn-sm" disabled={!reason.trim()}
              onClick={() => perform('preview', {changes: edits, reason})}>预览修改</button>
            {state.restore_id && <button type="button" className="btn btn-sm" disabled={!reason.trim()}
              onClick={() => perform('preview', {restore_id: state.restore_id, reason})}>预览撤销上次发布</button>}
          </div>
          <div data-history="" className="divide-y">
            <h4 className="py-1 font-medium">变更记录 · {state.history.length}</h4>
            {state.history.map(d => <details key={d.id} className="py-1.5">
              <summary className="cursor-pointer">{actions[d.action]}{d.number && '修订 ' + d.number}{d.restore_id && '（撤销）'} · {author(d)} · {new Date(d.at).toLocaleString()} · {d.reason}</summary>
              {d.delta && <Difference delta={d.delta}/>}
              {d.can_restore && d.id !== state.restore_id && (
                <button type="button" className="btn btn-xs mt-2" disabled={!reason.trim()}
                  onClick={() => perform('preview', {restore_id: d.id, reason})}>
                  仅撤销修订 {d.number} · 先在上方填写原因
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
