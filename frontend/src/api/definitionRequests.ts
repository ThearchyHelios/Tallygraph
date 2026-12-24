import { post } from './http'
import type { Preview } from './businessDefinitions'

export const operations = {disable: '停用', delete: '删除', restore: '恢复'}
export const statusLabels = {submit: '待审核', approve: '已通过，待处理', reject: '已驳回', withdraw: '已撤回', execute: '已执行'}
export type Operation = keyof typeof operations
type Action = keyof typeof statusLabels
export type RequestItem = {
  id: string; name: string; caption: string; operation: Operation; status: Action
  at: string; actor: string | null; mine: boolean; stale: boolean; reason: string; edition: number
  origin: 'workflow' | 'modeling' | 'independent'; can_restore: boolean
}
type Assessment = {impact: Preview['impact']; blocked: string}
export type RequestState = RequestItem & Assessment & {
  ref: string | null; restore_of: string; changed: boolean; allowed: Action[]
  history: {action: Action; at: string; actor: string | null; verified: boolean; reason?: string;
    result?: 'enabled' | 'disabled' | 'deleted'; edition?: number}[]
}
export type AssessmentPreview = Assessment & Pick<RequestItem, 'name' | 'caption' | 'edition' | 'operation'> & {receipt: string; change_policy: Preview['change_policy']}
export type RequestAction = {
  action: Action; request_id?: string; ref?: string; operation?: Operation; reason?: string; restore_of?: string
}
const url = '/chat/definitions/requests'
export const definitionRequests = {
  list: () => post<{items: RequestItem[]}>(url, {action: 'list'}),
  state: (request_id: string) => post<RequestState>(url, {action: 'state', request_id}),
  preview: (input: RequestAction) => post<AssessmentPreview>(url, input),
  confirm: (input: RequestAction, receipt: string) => post<{id: string}>(url, {...input, receipt}),
}
