import { chatTurns, type ChatFeedback } from '../api/chatTurns'
import { rememberFeedback } from '../store/chat'

export const FEEDBACK_REASONS = [
  { code: 'wrong_table', label: '选错表或列' },
  { code: 'wrong_caliber', label: '业务口径不符' },
  { code: 'missing_filter', label: '遗漏筛选条件' },
  { code: 'data_issue', label: '数据异常' },
] as const

/** 仅返回目标题集的实际题号。草稿、过期响应都不能当作入库回执。 */
export async function addCorrection(turnId: string, feedback: ChatFeedback, suiteId: string) {
  const { saved_case: saved, is_bad_case } = await chatTurns.distill(turnId, {
    save_to_suite_id: suiteId, expected_submitted_at: feedback.submitted_at,
  })
  if (!is_bad_case || !saved?.id || saved.suite_id !== suiteId) {
    throw new Error('未确认题目已入库，请刷新题集核对后重试。')
  }
  rememberFeedback(turnId, { ...feedback, saved_case_id: saved.id, saved_suite_id: saved.suite_id })
  return saved
}
