import { useEffect, useState } from 'react'
import { api } from '../../api/client'
import type { PendingCorrection } from '../../api/chatTurns'
import { ErrorNotice, Modal, Spinner, toast } from '../../components/ui'
import { addCorrection, FEEDBACK_REASONS } from '../../lib/corrections'
import type { EvalSuite } from '../../typesEval'

const PAGE_SIZE = 20

export function CorrectionReview({ suite, onSaved }: { suite: EvalSuite; onSaved: (caseId: string) => void }) {
  const [open, setOpen] = useState(false)
  const [offset, setOffset] = useState(0)
  const [page, setPage] = useState<{ items: PendingCorrection[]; total: number } | null>(null)
  const [selected, setSelected] = useState('')
  const [points, setPoints] = useState<string[] | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const [retry, setRetry] = useState(0)
  const current = page?.items.find((item) => item.turn_id === selected)
  const reason = FEEDBACK_REASONS.find((r) => r.code === current?.feedback.reason)

  useEffect(() => {
    if (!open) return
    let active = true
    setError(null)
    setPage(null)
    setSelected('')
    setPoints(null)
    void api.chatTurns.feedbackQueue(offset, PAGE_SIZE).then((result) => {
      if (!active) return
      setPage(result)
      setSelected(result.items[0]?.turn_id ?? '')
    }).catch((e) => { if (active) setError(e) })
    return () => { active = false }
  }, [open, offset, retry])

  const review = async (item: PendingCorrection) => {
    setBusy(true)
    setError(null)
    try {
      if (!points) {
        const draft = await api.chatTurns.distill(item.turn_id, { expected_submitted_at: item.feedback.submitted_at })
        const next = draft.eval_case_draft.expectations.flatMap((e) => e.points ?? [])
        if (!draft.is_bad_case || !next.length) throw new Error('未找到纠错要点，请刷新后核对。')
        setPoints(next)
        return
      }
      const saved = await addCorrection(item.turn_id, item.feedback, suite.id)
      setOpen(false)
      toast.ok(`已加入「${suite.name}」`)
      onSaved(saved.id)
    } catch (e) {
      setError(e)
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <button type="button" className="btn btn-sm" data-review-feedback="" disabled={suite.archived}
              onClick={() => { setOffset(0); setOpen(true) }}>从问数纠错加题</button>
      <Modal open={open} title={`从问数纠错加题 · ${suite.name}`} onClose={() => { if (!busy) setOpen(false) }}
             footer={<>
               <button type="button" className="btn btn-sm" disabled={busy} onClick={() => setOpen(false)}>关闭</button>
               {current && <button type="button" className="btn btn-sm btn-primary" disabled={busy || suite.archived}
                                   data-review-action={points ? 'save' : 'preview'} onClick={() => void review(current)}>
                 {busy && <Spinner size={12} />}
                 {points ? '确认加入当前题集' : '预览评测要点'}
               </button>}
             </>}>
        <div className="space-y-3 break-words text-xs">
          {!!error && <ErrorNotice error={error} onRetry={() => setRetry((n) => n + 1)} />}
          {!error && !page && <Spinner size={14} />}
          {page && (
            <div className="flex items-center gap-2">
              <span className="mr-auto text-dim">{page.total ? `待复核 ${page.total} 条` : '暂无待复核的纠错'}</span>
              {offset > 0 && <button className="btn btn-xs" disabled={busy} onClick={() => setOffset(offset - PAGE_SIZE)}>上一页</button>}
              {offset + PAGE_SIZE < page.total && <button className="btn btn-xs" disabled={busy} onClick={() => setOffset(offset + PAGE_SIZE)}>下一页</button>}
              <button className="btn btn-xs" disabled={busy} onClick={() => setRetry((n) => n + 1)}>刷新</button>
            </div>
          )}
          {current && (
            <>
              <select className="field" aria-label="待复核的问题" data-review-selection="" disabled={busy} value={selected}
                      onChange={(e) => { setSelected(e.target.value); setPoints(null); setError(null) }}>
                {page?.items.map((item, index) =>
                  <option key={item.turn_id} value={item.turn_id}>{offset + index + 1}. {item.question}</option>)}
              </select>
              <p>{current.question}</p>
              <p className="text-dim">原回答摘要 · {current.answer || '无'}</p>
              <p className="whitespace-pre-wrap">{reason?.label || '纠错说明'} · {current.feedback.note || '未补充说明'}</p>
              {points && (
                <div data-review-points="" className="space-y-1 rounded-lg border bg-bg p-3">
                  <p className="font-medium">文字核对要点</p>
                  <p className="whitespace-pre-wrap">{points.join('')}</p>
                  <p className="text-dim">仅作文字核对，不计入数值准确率。原回答不会作为标准答案，正式口径不变。</p>
                </div>
              )}
            </>
          )}
        </div>
      </Modal>
    </>
  )
}
