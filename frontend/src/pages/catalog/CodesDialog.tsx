import { useState } from 'react'
import { Sparkles } from 'lucide-react'
import { api } from '../../api/client'
import type { CatalogItem } from '../../types'
import { isComposing, Modal, Spinner, toast } from '../../components/ui'
import { formatDateTime, formatTime } from '../../lib/format'
import { CODES_TEXT as KT } from '../../lib/terms'
import { StatusChip } from './parts'
import { codesComplete } from './model'

// ===========================================================================
// 填写码值的含义。数据剖析只知道列里出现过哪些取值（码值候选的含义是空串），含义要人填：逐个码值一个输入框，
// 比在编辑模式里改「码值=含义」的多行文字省事。保存走整份提交，这一项记为人工填写、已确认；
// 暂不清楚的含义可以留空，表格里照旧显示「含义待填写」。
// 底下的「已列出全部取值」写明当前是否已列全，可以勾选或取消：只有勾了的码值表，SQL 检查才会提醒「取值不在码值表中」。
// ===========================================================================

export function CodesDialog({ sourceId, table, column, item, saving, onSave, onClose }: {
  sourceId?: string
  table?: string
  column: string
  item: CatalogItem<Record<string, string>>
  saving: boolean
  /** 新的码值对照（码值不变，只改含义）和「已列出全部取值」 */
  onSave: (value: Record<string, string>, complete: boolean) => void
  onClose: () => void
}) {
  const [initial] = useState(() => ({ ...item.value }))
  const [value, setValue] = useState<Record<string, string>>(initial)
  const [wasComplete] = useState(() => codesComplete(item))
  const [complete, setComplete] = useState(wasComplete)
  const [inferring, setInferring] = useState(false)
  const codes = Object.keys(initial)
  const dirty = complete !== wasComplete || codes.some((k) => (value[k] ?? '').trim() !== (initial[k] ?? '').trim())
  const blankCount = codes.filter((k) => !(value[k] ?? '').trim()).length
  const save = () => {
    if (!dirty || saving) return
    onSave(Object.fromEntries(codes.map((k) => [k, (value[k] ?? '').trim()])), complete)
  }
  const inferMeanings = async () => {
    if (!sourceId || !table || inferring || !codes.length) return
    setInferring(true)
    try {
      const res = await api.datasources.inferCodes(sourceId, table, column, value)
      const rawRes = res as { codes?: Record<string, string>; meanings?: Record<string, string>; values?: Record<string, string> }
      const map = rawRes.codes ?? rawRes.meanings ?? rawRes.values ?? {}
      let filled = 0
      setValue((prev) => {
        const next = { ...prev }
        for (const k of codes) {
          if ((next[k] ?? '').trim()) continue
          const guessed = typeof map[k] === 'string' ? map[k].trim() : ''
          if (guessed) {
            next[k] = guessed
            filled += 1
          }
        }
        return next
      })
      if (filled > 0) toast.ok(`已自动填充 ${filled} 项空缺码值含义，请确认后保存`)
      else toast.info('暂无可补充的空缺码值含义')
    } catch (e) {
      toast.error(e)
    } finally {
      setInferring(false)
    }
  }
  return (
    <Modal open onClose={onClose} dirty={dirty} width={520} title={KT.title(column)}
           footer={(
             <>
               <button type="button" className="btn" onClick={onClose}>{KT.cancel}</button>
               <button type="button" className="btn btn-primary" disabled={!dirty || saving} onClick={save} data-codes-save="">
                 {saving ? <Spinner size={11} /> : null} {KT.save}
               </button>
             </>
           )}>
      <div className="space-y-3" data-codes-dialog={column}>
        <div className="flex flex-wrap items-center gap-1.5 text-2xs text-faint">
          <StatusChip status={item.status} source={item.source} />
          <span className="flex-1" />
          {sourceId && table && codes.length > 0 && (
            <button type="button" className="btn btn-xs" disabled={inferring || saving || blankCount === 0}
                    title={blankCount === 0 ? '当前码值均已填写含义' : '根据表列上下文与码值样本推断空缺的中文含义，供人工确认'}
                    onClick={() => void inferMeanings()} data-codes-infer="">
              {inferring ? <Spinner size={11} /> : <Sparkles size={11} aria-hidden />}
              <span>{inferring ? '正在推断…' : '助手推断含义'}</span>
            </button>
          )}
        </div>
        {item.note && (
          <div className="rounded border bg-bg px-2 py-1.5 text-2xs leading-relaxed text-dim" data-codes-note="">
            <span className="text-faint">{KT.note}：</span>{item.note}
            {/* 说明里不带日期，时间看这一项的 updated_at（按本地时间显示） */}
            {item.updated_at && (
              <span className="tnum ml-1 text-faint" title={formatDateTime(item.updated_at)} data-codes-note-at="">（{formatTime(item.updated_at)}）</span>
            )}
          </div>
        )}
        <div className="overflow-hidden rounded-lg border">
          <table className="w-full border-collapse text-xs">
            <thead>
              <tr className="border-b bg-elev text-left text-2xs text-faint">
                <th scope="col" className="w-[32%] px-3 py-1.5 font-medium">{KT.head.code}</th>
                <th scope="col" className="px-2 py-1.5 font-medium">{KT.head.meaning}</th>
              </tr>
            </thead>
            <tbody>
              {codes.map((k, i) => (
                <tr key={k} className="border-b border-hairline last:border-b-0">
                  <th scope="row" className="mono px-3 py-1 text-left font-normal [overflow-wrap:anywhere]">
                    <label htmlFor={`codes-${column}-${i}`}>{k}</label>
                  </th>
                  <td className="px-2 py-1">
                    <input id={`codes-${column}-${i}`} className="field !py-1" value={value[k] ?? ''} placeholder={KT.placeholder}
                           maxLength={500} autoFocus={i === codes.findIndex((c) => !(initial[c] ?? '').trim())}
                           onChange={(e) => setValue((v) => ({ ...v, [k]: e.target.value }))}
                           // 回车保存；输入法组字时的回车是选词，不算
                           onKeyDown={(e) => { if (e.key === 'Enter' && !isComposing(e)) { e.preventDefault(); save() } }}
                           data-code={k} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <label className="flex items-start gap-2 rounded border bg-bg px-2 py-1.5 text-xs" data-codes-complete-field={complete ? 'true' : 'false'}>
          <input type="checkbox" className="mt-[3px]" checked={complete} onChange={(e) => setComplete(e.target.checked)} data-codes-complete="" />
          <span className="min-w-0">
            <span className="font-medium">{KT.complete}</span>
            <span className="block text-2xs leading-relaxed text-faint">{KT.completeHint}</span>
          </span>
        </label>
        <p className="text-2xs leading-relaxed text-faint">{KT.hint}</p>
      </div>
    </Modal>
  )
}
