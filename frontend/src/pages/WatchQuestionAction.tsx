import { Bell } from 'lucide-react'
import { Link } from 'react-router-dom'
import type { WatchQuestionDraft } from '../api/monitoring'

export function WatchQuestionAction({turnId}: {turnId: string}) {
  return <Link className="btn btn-xs" data-testid="watch-question"
    to={'/monitoring/watches?question=' + encodeURIComponent(turnId)}>
    <Bell size={13} /> 跟踪这个结果
  </Link>
}

export function QuestionObjects({draft, selected, confirmAll, update, open}: {
  draft: WatchQuestionDraft
  selected: string[]
  confirmAll: boolean
  update: (refs: string[], all: boolean) => void
  open: (id: string) => void
}) {
  const interval = draft.start === draft.end ? draft.start : draft.start + ' 至 ' + draft.end
  const unit = {day: '日', week: '周', month: '月'}[draft.grain]
  return <div className="space-y-2 text-xs leading-relaxed" data-testid="question-objects">
    <p>已核对问数结果 · {interval} · 版本 {draft.edition}</p>
    <p>后续按{unit}检查新数据，沿用原指标和业务时区（{draft.timezone}）。</p>
    {draft.watches.length > 0 && <div className="space-y-1">
      <b>这个结果已有监控，可直接查看</b>
      {draft.watches.map(w => <button type="button" key={w.id} className="block text-accent" onClick={() => open(w.id)}>
        {w.name} · {{draft: '草稿', active: '已启用', shadow: '试运行', archived: '已归档', paused: '已暂停'}[w.state]} →
      </button>)}
    </div>}
    {!!draft.filters.length && <p className="font-medium">沿用筛选 · {draft.filters.join('、')}</p>}
    {draft.objects.length > 0 ? <>
      <p>请勾选要逐个检查的对象。未选对象和以后新增的对象均不会自动加入。</p>
      <div className="max-h-44 overflow-auto rounded border p-2">
        {draft.objects.map(({ref, label}) => <label key={ref} className="flex cursor-pointer gap-2 p-1">
          <input type="checkbox" checked={selected.includes(ref)}
            onChange={e => update(e.target.checked ? [...selected, ref] : selected.filter(k => k !== ref), false)} />
          {label}
        </label>)}
      </div>
      <span>已选择 {selected.length} 个对象</span>
    </> : !draft.filters.length && <label className="flex gap-2">
      <input type="checkbox" checked={confirmAll} onChange={e => update([], e.target.checked)} />
      确认按原问数范围汇总全部已授权对象
    </label>}
  </div>
}
