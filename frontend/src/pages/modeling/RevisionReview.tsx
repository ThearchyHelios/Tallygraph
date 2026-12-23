import { useState } from 'react'
import type { ModelingCandidate } from '../../api/modeling'

type Review = NonNullable<ModelingCandidate['pending_revision']>
type Item = Review['fields'][number]

const terms: Record<string, string> = {
  business_date: '来源业务日期', factory_calendar: '按业务日历映射',
  registration_date: '登记日', occurrence_date: '发生日',
  shift_start_date: '完整区间开始日', shift_end_date: '完整区间结束日',
  distinct_day_capacity: '同一日只计一次', pre_aggregate_by_grain: '先按统计粒度汇总',
  day: '按日', week: '按周', month: '按月',
}

function description(item: Item, value: unknown) {
  if (value == null || value === '') return '未填写'
  const text = String(value)
  if (item.field === 'business_summary' || item.field === 'unit') return text
  if (item.field === 'threshold_hint') return text.replace(/ pp$/, ' 个百分点')
  return terms[text] ?? text
}

export function RevisionReview({review, technical, busy, onConfirm}: {
  review: Review
  technical: boolean
  busy: boolean
  onConfirm: (accept: string[], reject: string[]) => void
}) {
  const changes = review.fields.filter(f => f.state !== 'missing')
  const [checked, setChecked] = useState(() => changes.filter(f => f.auto_acceptable).map(f => f.field))
  const omitted = review.fields.filter(f => f.state === 'missing')
  const impact = review.impact
  return (
    <section aria-label="核对规范变化" className="space-y-3 rounded-lg border bg-elev/30 p-4 text-xs">
      <h3 className="font-semibold">{review.title} · {review.version}</h3>
      <p className="text-dim">只采纳勾选的内容，未勾选的保留原值。保存后仍须试算并经授权发布。</p>
      {changes.map(f => (
        <div key={f.field} className="space-y-2 rounded-lg border bg-panel p-3">
          <label className="flex flex-wrap items-center gap-2 font-medium">
            <input type="checkbox" aria-label={'采纳' + f.label} checked={checked.includes(f.field)}
              onChange={e => setChecked(e.target.checked ? [...checked, f.field] : checked.filter(k => k !== f.field))} />
            {f.label}
            {(f.is_local_override_protected || f.state === 'conflict') &&
              <span className="text-[var(--warn)]">与已确认内容冲突，请核对后选择</span>}
            {f.state === 'manual' && <span className="text-dim">缺少原始版本，请人工核对</span>}
          </label>
          <dl className="grid gap-3 break-words sm:grid-cols-2">
            <div><dt className="mb-1 text-dim">当前草稿</dt><dd>{description(f, f.local_l)}</dd></div>
            <div><dt className="mb-1 text-dim">新版建议</dt><dd>{description(f, f.revised_r)}</dd></div>
          </dl>
        </div>
      ))}
      {omitted.length > 0 && <p className="text-dim">
        新规范未说明{omitted.map(f => '「' + f.label + '」').join('、')}，保留原值。
      </p>}
      {technical && <details>
        <summary className="cursor-pointer text-dim">查看原始版本</summary>
        {changes.map(f => <p key={f.field} className="mt-2">{f.label}　{description(f, f.baseline_b)}</p>)}
      </details>}
      {impact ? <p>当前有 {impact.watches} 个监控、{impact.plans} 个归因方案和 {impact.metrics} 项指标引用。
        保存到草稿不会切换正在使用的口径。</p>
        : <p>保存到草稿不会影响现有查询和监控。发布前由搭建人员核对引用情况。</p>}
      <button type="button" className="btn btn-sm btn-primary" disabled={busy}
        onClick={() => onConfirm(checked, changes.map(f => f.field).filter(key => !checked.includes(key)))}>
        {busy ? '保存中…' : checked.length ? '将所选修改保存到草稿' : '确认全部保留原值'}
      </button>
    </section>
  )
}
