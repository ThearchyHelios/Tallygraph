import type { ScenarioSheet } from './ScenarioCompare'

type Save = (path: string, body: object) => Promise<void>

export type Receipt = {
  id: string
  actor: string
  created_at: string
  revision: number
  choice: string
  state: string
  reason: string
  receipt_hash: string
  approval_task_id: string | null
  current: boolean
  can_review: boolean
  reviewed_by?: string
  reviewed_at?: string
  review_note?: string
}

const choices: Record<string, string> = {
  baseline: '不行动', supplement: '补证再议', low: '采用保守方案', high: '采用积极方案',
}
const states: Record<string, string> = {
  recorded: '已记录', pending: '等待独立审批', approved: '已批准', rejected: '已驳回',
  needs_revalidation: '原待批项已失效，需重新核验',
}
const timestamp = (s: string) => new Date(s).toLocaleString('zh-CN')
const field = 'field mt-1 w-full'

export function DecisionPanel({ sheet, save }: { sheet: ScenarioSheet; save?: Save }) {
  const receipt = sheet.decision
  const endpoint = '/monitoring/scenarios/' + encodeURIComponent(sheet.id) + '/decisions'
  if (!receipt) {
    if (!save || !['ready', 'discussion'].includes(sheet.state)) return null
    return (
      <form className="space-y-3 rounded-lg border p-3" aria-label="形成决定" onSubmit={e => {
        e.preventDefault()
        const data = new FormData(e.currentTarget)
        void save(endpoint, {
          expected_revision: sheet.revision, choice: data.get('choice'), reason: data.get('reason'),
        })
      }}>
        <h3 className="font-semibold">对修订 {sheet.revision} 形成决定</h3>
        <label className="block">选择
          <select className={field} name="choice" required defaultValue="">
            <option value="" disabled>请选择处理方式</option>
            {Object.entries(choices).map(([key, text]) => {
              const adopt = key === 'low' || key === 'high'
              const feasible = sheet.result.options.find(row => row.id === key)?.feasible
              return <option key={key} value={key} disabled={adopt && (sheet.state !== 'ready' || !feasible)}>
                {text}{adopt && (!feasible ? '（不可行）' : sheet.state !== 'ready' ? '（仅供讨论）' : '（需审批）')}
              </option>
            })}
          </select>
        </label>
        <label className="block">决定理由<textarea className={field} name="reason" rows={2} required maxLength={500} /></label>
        <p className="text-xs text-dim">每份修订只能决定一次。采用方案须由另一名管理员审批。系统保留凭证，不会执行外部动作或更改排程。</p>
        <button type="submit" className="btn btn-sm btn-primary">提交决定</button>
      </form>
    )
  }
  return (
    <section className="space-y-2 rounded-lg border p-3" aria-label="决策凭证">
      <h3 className="font-semibold">决策凭证 · 修订 {receipt.revision} · {states[receipt.state]}</h3>
      <p>{choices[receipt.choice]} · {receipt.actor} · {timestamp(receipt.created_at)}</p>
      <p className="break-words">{receipt.reason}</p>
      {receipt.reviewed_by && receipt.reviewed_at && (
        <p className="break-words">审批人 {receipt.reviewed_by} · {timestamp(receipt.reviewed_at)} · {receipt.review_note}</p>
      )}
      <p className="text-xs text-dim">
        {!receipt.current && '仅作历史留存。'}系统只记录决定，不会执行外部动作或更改排程。
      </p>
      <details>
        <summary className="cursor-pointer text-xs">查看凭证编号与校验值</summary>
        <p className="break-all font-mono text-xs">{receipt.id}<br />{receipt.receipt_hash}</p>
      </details>
      {save && receipt.can_review && (
        <form className="space-y-2 border-t pt-2" aria-label="审批固定修订" onSubmit={e => {
          e.preventDefault()
          const submitter = (e.nativeEvent as SubmitEvent).submitter
          if (!(submitter instanceof HTMLButtonElement)) return
          void save(endpoint + '/' + encodeURIComponent(receipt.id) + '/actions', {
            expected_revision: receipt.revision, receipt_hash: receipt.receipt_hash,
            action: submitter.value, note: new FormData(e.currentTarget).get('note'),
          })
        }}>
          <p className="text-xs text-dim">批准前将按原范围重读两期来源，核对净数量和固定总量。若依据或假设已变更，需重新提交。</p>
          <label className="block">审批意见<textarea className={field} name="note" rows={2} maxLength={500} required /></label>
          <div className="flex flex-wrap gap-2">
            <button type="submit" className="btn btn-sm btn-primary" value="approve">批准本修订</button>
            <button type="submit" className="btn btn-sm" value="reject">驳回本修订</button>
          </div>
        </form>
      )}
    </section>
  )
}
