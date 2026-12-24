import { useState } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { ClipboardList } from 'lucide-react'
import {
  definitionRequests, operations, statusLabels, type AssessmentPreview, type Operation,
  type RequestAction, type RequestState,
} from '../../api/definitionRequests'
import { ApiError } from '../../api/http'
import { PageHeader, Spinner } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { useAtLeast, usePrincipal } from '../../store/auth'
import { useLoad } from '../apps/shared'
import { Impact } from './DefinitionMaintenance'

const queue = '/metrics?requests=1'
const url = (id: string) => '/metrics?request=' + encodeURIComponent(id)
const origin = {workflow: '工作流发布', modeling: '建模发布', independent: '独立指标'}
const events = {submit: '提交申请', approve: '审核通过', reject: '驳回申请', withdraw: '撤回申请', execute: '执行变更'}
const result = {enabled: '已恢复', disabled: '已停用', deleted: '已删除，无法恢复'}
const confirmation = {submit: '确认提交申请', approve: '确认通过申请', withdraw: '确认撤回申请', reject: '确认驳回申请'}
const effect = {
  disable: '独立指标停用后，新提问不再选用该指标。需要时可回到本申请提出恢复。',
  delete: '删除会移除原指标，无法从申请恢复。若只是暂时不用，建议先停用。',
  restore: '恢复后，指标重新进入有权用户的可选范围。请核对当前数据来源和版本。',
}

function RequestForm({target, operation, record, execute, refresh}: {
  target?: string; operation?: Operation; record?: RequestState; execute?: boolean; refresh?: () => void
}) {
  const navigate = useNavigate()
  const location = useLocation()
  const [intent, setIntent] = useState<Operation>(operation ?? 'disable')
  const linked = (target && location.state?.definitionRef === target) ||
    (record?.can_restore && record.id === location.state?.restoreId && !execute)
  const [reason, setReason] = useState(() => linked && typeof location.state?.requirement === 'string'
    ? location.state.requirement as string : '')
  const missingReason = !reason.trim() || reason.length > 500
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [review, setReview] = useState<{draft: RequestAction; assessment: AssessmentPreview}>()
  async function check(draft: RequestAction) {
    setBusy(true)
    setError('')
    try {
      if (!review) {
        setReview({draft, assessment: await definitionRequests.preview(draft)})
        return
      }
      const {id} = await definitionRequests.confirm(review.draft, review.assessment.receipt)
      if (id === record?.id && !execute) {
        setReview(undefined)
        setReason('')
        refresh?.()
      } else navigate(url(id), {replace: true})
    } catch (e) {
      setReview(undefined)
      setError(e instanceof ApiError && e.status >= 400 && e.status < 500 ? e.message
        : '暂时无法确认结果，请查看申请记录后再决定是否重试。')
    } finally { setBusy(false) }
  }
  const action = review?.draft.action
  const item = review?.assessment
  const can = (choice: RequestAction['action']) => record?.allowed.includes(choice)
  const input = <label className="block space-y-1">
    <span>{target ? '申请原因' : record?.can_restore ? '恢复原因' : '驳回原因'}</span>
    <textarea className="block min-h-16 w-full rounded-md border bg-panel p-2" maxLength={500}
      value={reason} onChange={e => setReason(e.target.value)} />
    {reason.length > 500 && <span role="alert">原话超过 500 个字符，请精简原因后再提交。</span>}
  </label>
  return <fieldset disabled={busy} className="min-w-0 space-y-3 text-xs leading-relaxed">
    {error && <p role="alert" className="text-[var(--err)]">{error}</p>}
    {review && action && item ? <div className="space-y-3 rounded-lg border bg-panel p-3" data-request-preview="">
      <h3 className="font-semibold">核对{operations[item.operation]}申请 · {item.name} · {item.caption} · 版本 {item.edition}</h3>
      <div data-change-policy="">
        <p>{item.change_policy.consequence}</p>
        <p className="text-dim">{item.change_policy.actions.join(' · ')}</p>
      </div>
      {review.draft.reason && <p className="break-words">原因 · {review.draft.reason}</p>}
      <Impact impact={item.impact} />
      {item.blocked && <p>{item.blocked}</p>}
      {action === 'execute'
        ? <p className="font-semibold">确认后会立即{operations[item.operation]}此指标，操作将记录在本次申请中。</p>
        : <p>此次确认只更新申请记录。实际指标由有权搭建者在管理页单独确认处理。</p>}
      <div className="flex flex-wrap gap-2">
        <button className="btn btn-sm" type="button" onClick={() => setReview(undefined)}>返回核对</button>
        <button className="btn btn-sm btn-primary" type="button" onClick={() => void check(review.draft)}>
          {action === 'execute' ? '确认执行' + operations[item.operation] : confirmation[action]}
        </button>
      </div>
    </div> : target ? <>
      <div className="flex flex-wrap gap-3">
        {(['disable', 'delete'] as const).map(op => <label key={op} className="flex items-center gap-1">
          <input type="radio" name="operation" checked={intent === op} onChange={() => setIntent(op)} />
          {op === 'disable' ? '申请停用（推荐）' : '申请删除'}
        </label>)}
      </div>
      <p>{effect[intent]}</p>
      {input}
      <button type="button" disabled={missingReason} className="btn btn-sm btn-primary"
        onClick={() => void check({action: 'submit', operation: intent, ref: target, reason})}>预览申请</button>
    </> : record && (execute ? can('execute') ?
      <button type="button" className="btn btn-sm btn-primary" onClick={() =>
        void check({action: 'execute', request_id: record.id})}>核对并执行{operations[record.operation]}</button>
      : <p role="alert">当前申请不可执行，请返回申请核对版本、使用情况与审核状态。</p> : <>
      {(record.can_restore || can('reject')) && input}
      <div className="flex flex-wrap gap-2">
        {can('approve') && <button type="button" className="btn btn-sm btn-primary"
          onClick={() => void check({action: 'approve', request_id: record.id})}>核对并通过申请</button>}
        {can('reject') && <button type="button" className="btn btn-sm" disabled={missingReason}
          onClick={() => void check({action: 'reject', request_id: record.id, reason})}>驳回申请</button>}
        {can('withdraw') && <button type="button" className="btn btn-sm"
          onClick={() => void check({action: 'withdraw', request_id: record.id})}>撤回申请</button>}
        {can('execute') && <Link className="btn btn-sm btn-primary" to={'/ledger/calibers?request=' + encodeURIComponent(record.id)}>
          前往指标管理确认执行
        </Link>}
        {record.can_restore && <button className="btn btn-sm btn-primary" type="button" disabled={missingReason}
          onClick={() => void check({action: 'submit', operation: 'restore', restore_of: record.id, reason})}>申请恢复</button>}
      </div>
    </>)}
  </fieldset>
}

export function NewRequest({target, operation}: {target: string; operation: Operation}) {
  return <section className="mb-3 space-y-3 rounded-lg border bg-panel p-3" data-new-request="">
    <h2 className="text-sm font-semibold">申请停用或删除口径</h2>
    <p className="text-xs text-dim">请先核对下方口径和计算版本。申请及审批不会直接修改指标。建模或工作流发布的口径须回到原发布处处理。</p>
    <RequestForm target={target} operation={operation} />
  </section>
}

function RequestList() {
  const {data, error, reload} = useLoad(definitionRequests.list, [])
  const {state} = useLocation()
  const [params] = useSearchParams()
  const restore = params.get('operation') === 'restore'
  const [open, setOpen] = useState(false)
  if (error) return <Retry retry={reload} />
  if (!data) return <Spinner size={14} />
  const items = data.items.filter(r => restore ? r.can_restore : !open || r.status === 'submit' || r.status === 'approve')
  return <>
    {restore ? <div className="mb-3 space-y-2">
      <p>请核对名称、来源和版本，选择要恢复的原停用记录。</p>
      {typeof state?.requirement === 'string' && <p className="break-words">{state.requirement}</p>}
      <Link className="btn btn-xs" to={queue}>查看全部申请</Link>
    </div> : <label className="mb-3 flex items-center gap-2"><input type="checkbox" checked={open}
      onChange={e => setOpen(e.target.checked)} />只看待处理申请</label>}
    {items.length ? <ul className="divide-y rounded-lg border bg-panel">
      {items.map(r => <li key={r.id}>
        <Link to={url(r.id)} state={restore ? {restoreId: r.id, requirement: state?.requirement} : undefined}
          className="block space-y-1 break-words p-3 hover:bg-hover">
          <span className="block font-medium">{operations[r.operation]} · {r.name} · {r.caption} · 版本 {r.edition}</span>
          <span className="block">{statusLabels[r.status]}{r.stale ? ' · 原口径已变化' : r.can_restore ? ' · 可申请恢复' : ''}</span>
          <span className="block text-dim">{r.mine ? '我提交的' : r.actor || '未署名'} · {formatDateTime(r.at)} · {r.reason}</span>
        </Link>
      </li>)}
    </ul> : <p>{restore ? '当前没有可恢复的停用记录。已删除或已变更的版本无法从这里恢复。' : '当前没有可查看的申请。'}</p>}
  </>
}

function Retry({retry}: {retry: () => void}) {
  return <p role="alert">无法读取申请，请核对访问权限和网络。<button type="button" onClick={() => retry()} className="btn btn-xs">重试</button></p>
}

function RequestDetails({id, execute}: {id: string; execute: boolean}) {
  const {data: record, loading, error, reload} = useLoad(() => definitionRequests.state(id), [id])
  const builder = useAtLeast('builder')
  if (error) return <Retry retry={reload} />
  if (loading || !record) return <Spinner size={14} />
  return <section data-request-status={record.status} className="space-y-3 break-words rounded-lg border bg-panel p-4">
    <h2 className="text-sm font-semibold">{operations[record.operation]} · {record.name} · {record.caption}</h2>
    <p>{origin[record.origin]} · 版本 {record.edition} · <strong>{statusLabels[record.status]}</strong></p>
    {record.stale ? <p role="alert">申请指向的口径已变化，不能执行原申请。请重新选择当前版本。</p>
      : record.changed && <p role="alert">使用情况已变化，请重新审核。</p>}
    {record.status === 'approve' && <p>{record.origin === 'independent'
      ? '审核通过后仍需搭建者处理。只有实际操作成功后，申请才会显示已执行。'
      : '审核结果已记录。原发布内容由搭建者单独处理，进度请以原发布记录为准。'}</p>}
    {!execute && (record.status === 'approve' || record.status === 'submit') && <>
      <p>{effect[record.operation]}</p>
      <Impact impact={record.impact} />
      {record.blocked && <p>{record.blocked}</p>}
    </>}
    <div className="flex flex-wrap gap-2">
      {record.ref && <Link className="btn btn-xs" to={'/metrics?ref=' + encodeURIComponent(record.ref)}>
        {builder && record.origin !== 'independent' ? '查看口径及原发布入口' : '查看当前口径'}
      </Link>}
      {record.restore_of && <Link to={url(record.restore_of)} className="btn btn-xs">原停用申请</Link>}
    </div>
    <ol className="space-y-2 rounded-lg bg-soft p-3">
      {record.history.map((item, i) => <li key={i}>
        <div>{events[item.action]} · {item.actor || '未署名'}{!item.verified && '（未认证）'} · {formatDateTime(item.at)}</div>
        {item.reason && <p className="mt-1 text-dim">{item.reason}</p>}
        {item.result && <p className="mt-1 font-medium">{result[item.result]} · 版本 {item.edition}</p>}
      </li>)}
    </ol>
    <RequestForm record={record} execute={execute} refresh={() => void reload()} />
  </section>
}

export function DefinitionRequests({execute = false}: {execute?: boolean}) {
  const [params] = useSearchParams()
  const id = params.get('request')
  const user = usePrincipal()
  const back = id ? execute ? url(id) : queue : '/metrics'
  return <div className="flex h-full min-w-0 flex-col" data-definition-requests="">
    <PageHeader icon={<ClipboardList size={14} />} title={execute ? '管理指标卡片' : '停用、删除与恢复申请'}
      actions={<Link to={back} className="btn btn-xs">{id ? execute ? '返回申请' : '所有申请' : '返回指标目录'}</Link>} />
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div key={JSON.stringify([id, user?.username, user?.role, user?.groups, execute])}
        className="mx-auto max-w-3xl p-3 text-xs leading-relaxed sm:p-5">
        {id ? <RequestDetails id={id} execute={execute} /> : <RequestList />}
      </div>
    </div>
  </div>
}
