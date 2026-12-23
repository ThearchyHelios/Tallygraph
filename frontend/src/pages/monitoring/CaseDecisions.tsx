import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ApiError } from '../../api/http'
import { caseApi, type Action, type CaseItem, type Decision, type Rating, type Suggestion } from '../../api/monitoringCases'
import { Modal } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { monitoringRequestKey } from './monitoringRequestKey'

const operations = {
  review: '现场复核', submit: '提交审核', approve: '审核发布', reject: '驳回重改', revise: '修订方法',
  restore: '回退版本', retire: '撤回发布', misleading: '导致错误方向', helpful: '有帮助', unhelpful: '无帮助',
}
const guidance = {
  submit: '由独立的管理员审核。请确认来源与适用条件。',
  approve: '审核通过后，仅在相同安全域、口径、对象与有效期内推荐。',
  reject: '保留驳回依据，生成新草稿。',
  revise: '修订将暂停现有推荐，新方法需要重新审核。',
  retire: '撤回后，后续调查将不再推荐此版本。',
  restore: '回退至上一个已通过审核、仍然有效的不同方法，并保留修订记录。',
  misleading: '提交后立即撤回该方法，并阻止相同范围重复发布同一方法。',
  helpful: '仅记录本次使用情况，不自动扩大适用范围。',
  unhelpful: '说明不适用的条件，供后续审核。',
}
type Reload = (note?: string) => void

function DecisionDialog({ action, close, save, reload, children }: {
  action: Action | Rating
  close: () => void
  save: (form: FormData, key: string) => Promise<unknown>
  reload: Reload
  children: ReactNode
}) {
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const last = useRef({ data: '', key: '' })
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const serialized = JSON.stringify(Object.fromEntries(form))
    if (serialized !== last.current.data) last.current = { data: serialized, key: monitoringRequestKey() }
    setPending(true)
    try {
      await save(form, last.current.key)
      reload(`已记录「${operations[action]}」。`)
    } catch (e) {
      if (e instanceof ApiError && [401, 403, 404, 409].includes(e.status)) {
        reload('权限、来源或修订已变化，请核对最新状态。')
        return
      }
      setPending(false)
      setError('提交失败，请检查填写内容与当前可用状态后重试。')
    }
  }
  return <Modal open title={operations[action]} onClose={() => { if (!pending) close() }} width={590}
    footer={<>
      <button className="btn btn-sm" type="button" disabled={pending} onClick={close}>取消</button>
      <button className="btn btn-primary btn-sm" type="submit" disabled={pending} form="case-decision">确认{operations[action]}</button>
    </>}>
    <form id="case-decision" className="space-y-3 text-xs leading-5" onSubmit={submit}>
      <p className="font-medium">{guidance[action]}</p>
      {children}
      <label className="block">操作依据
        <textarea name="decision" rows={3} disabled={pending} required maxLength={600} className="field mt-1 w-full resize-y" />
      </label>
      {error && <p role="alert" className="text-[var(--err)]">{error}</p>}
    </form>
  </Modal>
}

export function Decisions({ item, history, actions, reload }: {
  item: CaseItem; history: Decision[]; actions: Action[]; reload: Reload
}) {
  const [selected, setSelected] = useState<Action>()
  return <div className="space-y-2">
    <details>
      <summary className="cursor-pointer font-medium">审核记录</summary>
      <ol className="my-2 divide-y rounded-lg border bg-bg px-3">
        {history.map(entry => <li key={entry.revision} className="flex flex-wrap gap-x-3 py-2">
          <strong>v{entry.revision} · {operations[entry.action]}{entry.restored_from ? ` · 沿用 v${entry.restored_from}` : ''}</strong>
          <span className="text-dim">{entry.actor} · {formatDateTime(entry.at)}</span>
          <span className="break-all">{entry.decision}</span>
        </li>)}
      </ol>
    </details>
    <div className="flex flex-wrap gap-2">
      {actions.map(action => <button type="button" key={action} onClick={() => setSelected(action)}
        className={`btn btn-sm ${['submit', 'approve'].includes(action) ? 'btn-primary' : ''}`}>{operations[action]}</button>)}
    </div>
    {selected && <DecisionDialog action={selected} close={() => setSelected(undefined)} reload={reload}
      save={(form, key) => caseApi.decide(item, selected, String(form.get('decision')), key,
        selected === 'revise' ? { method: String(form.get('method')), impact: String(form.get('impact')) } : undefined)}>
      <dl className="grid grid-cols-[6em_1fr] gap-2 break-words rounded-lg border bg-bg p-3">
        <dt className="text-dim">适用指标</dt><dd>{item.source.metric_key} v{item.source.metric_version} · {Object.values(item.source.scope).join(' / ') || '全量'}</dd>
        <dt className="text-dim">来源</dt><dd>{item.source.period_end} · 报告修订 {item.source.report_revision} · {item.reviewed_by}</dd>
        <dt className="text-dim">现场依据</dt><dd>{item.basis}</dd>
        <dt className="text-dim">核查方法</dt><dd>{item.method}</dd>
        <dt className="text-dim">适用与禁用</dt><dd>{item.conditions}</dd>
        <dt className="text-dim">反例与反证</dt><dd>{item.counterexample}</dd>
        <dt className="text-dim">预期影响</dt><dd>{item.impact}</dd>
        <dt className="text-dim">有效至</dt><dd>{formatDateTime(item.valid_until)}</dd>
      </dl>
      {selected === 'revise' && <>
        <label className="block">新核查方法<textarea name="method" rows={2} defaultValue={item.method} required maxLength={600} className="field mt-1 w-full" /></label>
        <label className="block">预期影响<input name="impact" defaultValue={item.impact} required maxLength={600} className="field mt-1 w-full" /></label>
      </>}
    </DecisionDialog>}
  </div>
}

export function Methods({ run, reload }: { run: string; reload: Reload }) {
  const [items, setItems] = useState<Suggestion[]>()
  const [failed, setFailed] = useState(false)
  const [feedback, setFeedback] = useState<{ item: Suggestion; rating: Rating }>()
  useEffect(() => {
    const controller = new AbortController()
    caseApi.recommendations(run, controller.signal).then(data => {
      if (!controller.signal.aborted) setItems(data.items)
    }).catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [run])
  const title = '本次核查可参考的方法'
  return <section aria-label={title} className="space-y-3 rounded-lg border bg-bg p-3 text-xs leading-5">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">{title}</h3>
      <Link to="/monitoring/reviews" className="text-accent hover:underline">返回全部复核</Link>
    </div>
    {failed ? <p role="alert">无法加载核查建议，请确认授权后刷新案例。</p>
      : !items ? <p role="status">正在核对有效方法…</p>
      : !items.length && <p className="text-dim">暂无符合当前范围和截止时间的方法。</p>}
    {items?.map(item => <div key={item.case_id} className="space-y-2">
      <p><strong>{item.kind === 'historical_counterexample' ? '历史反例' : '历史方法'} · v{item.revision}</strong>　{item.method}</p>
      <dl className="grid grid-cols-[6em_1fr] gap-1 break-words">
        <dt className="text-dim">相似点</dt><dd>{item.similarities.join('，')}</dd>
        <dt className="text-dim">差异与缺口</dt><dd>{item.differences.join('。')}</dd>
        <dt className="text-dim">适用条件</dt><dd>{item.conditions}</dd>
        <dt className="text-dim">反例</dt><dd>{item.counterexample}</dd>
        <dt className="text-dim">有效至</dt><dd>{formatDateTime(item.valid_until)}</dd>
      </dl>
      <div className="flex flex-wrap items-center gap-2">
        <span>本次核查反馈</span>
        {(['helpful', 'unhelpful', 'misleading'] as const).map(rating =>
          <button key={rating} className="btn btn-sm" type="button" onClick={() => setFeedback({ item, rating })}>{operations[rating]}</button>)}
      </div>
    </div>)}
    {feedback && <DecisionDialog action={feedback.rating} close={() => setFeedback(undefined)} reload={reload}
      save={(form, key) => caseApi.feedback(feedback.item, run, feedback.rating, String(form.get('decision')), key)}>
      <p>{feedback.item.method}</p>
    </DecisionDialog>}
  </section>
}
