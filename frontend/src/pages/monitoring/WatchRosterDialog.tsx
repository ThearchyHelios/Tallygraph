import { useState } from 'react'
import type { WatchDraftPreviewResult } from '../../api/monitoring'
import { Modal } from '../../components/ui'
import type { WatchRosterChoice } from './watchForm'

type Preview = NonNullable<WatchDraftPreviewResult['target_preview']>
type Scope = Record<string, string>

function candidates(preview: Preview) {
  const known = (preview.snapshot_objects ?? []).map((scope, index) => ({
    scope, label: preview.snapshot_labels?.[index] || Object.values(scope).join(' · '),
    included: !preview.roster_missing,
  }))
  const pending = (preview.pending_new_objects ?? []).map(row => ({
    scope: row.scope, label: row.scope_label || Object.values(row.scope).join(' · '), included: false,
  }))
  return [...known, ...pending]
}

export function WatchRosterDialog({preview, limit, onApply, onClose}: {
  preview: Preview
  limit: number
  onApply: (roster: WatchRosterChoice) => void
  onClose: () => void
}) {
  const [rows] = useState(() => candidates(preview))
  const [picked, setPicked] = useState(() => rows.map(row => row.included))
  const [query, setQuery] = useState('')
  const objects: Scope[] = rows.filter((_, i) => picked[i]).map(row => row.scope)
  const added = rows.filter((row, i) => !row.included && picked[i]).length
  const removed = rows.filter((row, i) => row.included && !picked[i]).length
  const visible = rows.map((row, i) => ({...row, i})).filter(row =>
    row.label.toLowerCase().includes(query.trim().toLowerCase()))
  const problem = !objects.length ? '请至少选择一个对象。' : objects.length > limit
    ? '已超过 ' + limit + ' 个对象的上限，请减少选择。' : ''

  return <Modal open title="核对跟踪名单" width={520} onClose={onClose} footer={<>
    <button className="btn btn-sm" type="button" onClick={onClose}>取消</button>
    <button className="btn btn-sm btn-primary" type="button" disabled={!!problem}
      onClick={() => onApply({objects, added, removed, version: preview.object_snapshot_version ?? 1})}>
      确认名单并填入表单
    </button>
  </>}>
    <div className="space-y-3 text-xs leading-relaxed" data-testid="watch-roster">
      <p>{preview.roster_missing ? '当前范围还没有确认过的名单，请勾选要跟踪的对象。' :
        '已勾选当前名单。勾选可纳入对象，取消勾选可移除。'}
        确认后只会填入表单，保存和切换版本前不影响正在运行的监控。</p>
      {preview.truncated && <p className="text-warn">仅展示部分候选对象。如未找到目标，请缩小跟踪范围后重试。</p>}
      {rows.length > 0 ? <>
        <input type="search" className="field" aria-label="搜索名单" value={query}
          onChange={e => setQuery(e.target.value)} placeholder="在这份名单中搜索…" />
        <div className="max-h-72 divide-y overflow-y-auto rounded-md border">
          {visible.map(({i, label, included}) =>
            <label className="flex cursor-pointer items-center gap-2 px-3 py-2 hover:bg-elev" key={i}>
              <input type="checkbox" checked={picked[i]}
                onChange={() => setPicked(previous => previous.map((on, j) => i === j ? !on : on))} />
              <span className="min-w-0 flex-1 break-words">{label}</span>
              <span className="text-dim">{included ? '当前名单' : '待纳入'}</span>
            </label>)}
          {!visible.length && <p className="p-3 text-dim">这份名单中没有匹配的对象。</p>}
        </div>
      </> : <p className="text-warn">当前没有可选对象，请核对业务范围和历史记录。</p>}
      <p role="status">已选 {objects.length} 个 · 新增 {added} 个 · 移除 {removed} 个</p>
      {problem && <p className="text-warn" role="alert">{problem}</p>}
    </div>
  </Modal>
}
