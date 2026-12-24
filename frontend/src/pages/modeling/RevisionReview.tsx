import { useState } from 'react'
import type { ModelingCandidate, ModelingImpactPreview, ModelingVerificationComparison } from '../../api/modeling'

type Review = NonNullable<ModelingCandidate['pending_revision']>
type Item = Review['fields'][number]

const terms: Record<string, string> = {
  business_date: '来源业务日期', factory_calendar: '按业务日历映射',
  registration_date: '登记日', occurrence_date: '发生日',
  shift_start_date: '完整区间开始日', shift_end_date: '完整区间结束日',
  distinct_day_capacity: '同一日只计一次', pre_aggregate_by_grain: '先按统计粒度汇总',
  day: '按日', week: '按周', month: '按月',
}

function description(item: Pick<Item, 'field'>, value: unknown) {
  if (value == null || value === '') return '未填写'
  if (typeof value === 'object') return '需由维护者核对'
  const text = String(value)
  if (item.field === 'business_summary' || item.field === 'unit') return text
  if (item.field === 'threshold_hint') return text.replace(/ pp$/, ' 个百分点')
  return terms[text] ?? (text.includes('_') ? '需由维护者核对' : text)
}

export function RevisionReview({review, technical, busy, onConfirm}: {
  review: Review
  technical: boolean
  busy: boolean
  onConfirm: (accept: string[], reject: string[]) => void
}) {
  const reviewFirst = (f: Item) => f.is_local_override_protected || f.state === 'conflict' || f.state === 'manual'
  const changes = review.fields.filter(f => f.state !== 'missing' && f.state !== 'unchanged')
    .sort((a, b) => Number(reviewFirst(b)) - Number(reviewFirst(a)))
  const [checked, setChecked] = useState(() => changes.filter(f => f.auto_acceptable && !reviewFirst(f)).map(f => f.field))
  const omitted = review.fields.filter(f => f.state === 'missing')
  const impact = review.impact
  return (
    <section aria-label="核对规范变化" className="space-y-3 rounded-lg border bg-elev/30 p-4 text-xs">
      <h3 className="font-semibold">{review.title} · {review.version}</h3>
      <div role="status" className="flex flex-wrap gap-x-3 gap-y-1" data-revision-counts="">
        <span>建议修改 {changes.length} 项</span>
        {changes.some(reviewFirst) && <span className="text-warn">需人工核对 {changes.filter(reviewFirst).length} 项</span>}
        <span className="font-medium text-[var(--accent)]">已选 {checked.length} 项</span>
        <span>保留原值 {changes.length - checked.length + omitted.length} 项</span>
      </div>
      {impact ? <p>当前有 {impact.watches} 个监控、{impact.plans} 个归因方案和 {impact.metrics} 项指标引用。
        保存到草稿不会切换正在使用的口径。</p>
        : <p>保存到草稿不会影响现有查询和监控。发布前由搭建人员核对引用情况。</p>}
      <p className="text-dim">只采纳勾选的内容，未勾选的保留原值。保存后仍须试算并经授权发布。</p>
      {changes.map(f => (
        <div key={f.field} className="space-y-2 rounded-lg border bg-panel p-3">
          <label className="flex flex-wrap items-center gap-2 font-medium">
            <input type="checkbox" aria-label={'采纳' + f.label} disabled={busy} checked={checked.includes(f.field)}
              onChange={e => setChecked(e.target.checked ? [...checked, f.field] : checked.filter(k => k !== f.field))} />
            {f.label}
            <span className="text-dim">{checked.includes(f.field) ? '将采纳建议' : '将保留原值'}</span>
            {(f.is_local_override_protected || f.state === 'conflict') &&
              <span className="text-[var(--warn)]">与已确认内容冲突，请核对后选择</span>}
            {f.state === 'manual' && <span className="text-dim">缺少原始版本，请人工核对</span>}
          </label>
          <dl className="grid gap-3 break-words sm:grid-cols-2">
            <div><dt className="mb-1 text-dim">当前草稿</dt><dd>{description(f, f.local_l)}</dd></div>
            <div className={checked.includes(f.field) ? 'rounded bg-accent-soft p-1.5' : undefined}><dt className="mb-1 text-dim">新版建议</dt><dd>{description(f, f.revised_r)}</dd></div>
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
      <button type="button" className="btn btn-sm btn-primary" disabled={busy}
        onClick={() => onConfirm(checked, changes.map(f => f.field).filter(key => !checked.includes(key)))}>
        {busy ? '保存中…' : checked.length ? '将所选修改保存到草稿' : '确认全部保留原值'}
      </button>
    </section>
  )
}

/** Always name the source of the comparison, including when no revision is pending. */
export function CurrentSettings({metric}: {metric: ModelingCandidate}) {
  const summary = metric.payload.business_summary
  const labels = ['unit', 'default_time_grain'].flatMap(field => {
    const value = metric.payload[field]
    return value ? [description({field}, value)] : []
  })
  if (!summary && !labels.length) return null
  return <div className="space-y-1 rounded-md bg-soft p-3 leading-relaxed [overflow-wrap:anywhere]" data-current-settings="">
    <p className="font-medium">本次比较依据 · {metric.status === 'published' ? '已发布版本' : '当前草稿'}</p>
    {typeof summary === 'string' && <p>{summary}</p>}
    {!!labels.length && <p className="text-dim">{labels.join(' · ')}</p>}
  </div>
}

/** Draft fields are supplied from the saved baseline, including on a fresh visit. */
export function DraftChanges({metric}: {metric: ModelingCandidate}) {
  const fields = metric.draft_changes
  if (!fields?.length) return null
  return <section aria-label="未发布的业务变动" data-draft-changes=""
                  className="min-w-0 space-y-2 rounded-lg border bg-panel p-3 text-xs leading-relaxed [overflow-wrap:anywhere]">
    <h3 className="font-semibold">{metric.label} · 与上次发布记录相比，{fields.length} 项业务设置有变化</h3>
    {fields.map(f => <div key={f.field} className="space-y-1 border-t pt-2">
      <p className="font-medium">{f.label}</p>
      <dl className="grid gap-2 sm:grid-cols-2">
        {'previous' in f && <div><dt className="text-dim">上次发布记录</dt><dd>{description(f, f.previous)}</dd></div>}
        <div className="rounded bg-accent-soft p-1.5">
          <dt className="text-dim">当前草稿</dt><dd>{description(f, f.draft)}</dd>
        </div>
      </dl>
    </div>)}
    <p className="text-dim">草稿尚未发布。请用试算结果核对数值变化，再预览受影响的监控。</p>
  </section>
}

export function TrialChanges({rows}: {rows: ModelingVerificationComparison[]}) {
  const comparable = rows.filter(r => r.diff_vs_live != null && r.live_value != null && r.candidate_value != null)
  const changed = comparable.filter(r => r.diff_vs_live !== 0)
  return <p className="text-xs leading-relaxed" data-trial-changes="">
    {comparable.length ? <>共 {rows.length} 条样本，{comparable.length} 条可与线上旧口径比较，
      按试算精度有 {changed.length} 条数值变化。</> : '本次没有可与线上旧口径比较的样本。'}
    <span className="text-dim"> 核验结论以独立参考值及容差为准。</span>
  </p>
}

export function PublicationPolicy({policy}: {policy: NonNullable<ModelingImpactPreview['change_policy']>}) {
  return <section aria-label="本次发布会改变什么" className="space-y-1.5 rounded-lg border bg-panel p-3 text-xs leading-relaxed">
    <h3 className="font-semibold">{policy.title}</h3>
    <p>{policy.consequence}</p>
    <ol className="list-decimal space-y-1 pl-4 text-dim">
      {policy.actions.map(action => <li key={action}>{action}</li>)}
    </ol>
  </section>
}
