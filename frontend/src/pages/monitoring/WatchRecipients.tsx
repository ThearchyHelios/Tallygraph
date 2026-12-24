import { useEffect, useState } from 'react'
import { monitoringChannels, type MonitoringChannel } from '../../api/monitoringChannels'
import { NOTIFY_TEXT } from '../../lib/terms'
import type { WatchFormState } from './watchForm'

function selection(bindings: unknown[], choices: MonitoringChannel[]) {
  const matched = new Map<string, number>()
  const stale: number[] = []
  bindings.forEach((item, index) => {
    const link = item as Record<string, unknown> | null
    const exact = link?.kind === 'notify_channel' && Object.keys(link).length === 3 &&
      choices.find(c => c.id === link.id && c.revision === link.revision)
    if (exact && !matched.has(exact.id)) matched.set(exact.id, index)
    else stale.push(index)
  })
  return {matched, stale}
}

export function WatchRecipients({form, update, canManage}: {
  form: WatchFormState
  update: (form: WatchFormState) => void
  canManage: boolean
}) {
  const [channels, setChannels] = useState<MonitoringChannel[] | 'failed' | null>(null)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (!canManage) return
    let current = true
    monitoringChannels().then(({items}) => {
      if (current) setChannels(items)
    }).catch(() => {
      if (current) setChannels('failed')
    })
    return () => { current = false }
  }, [canManage, attempt])

  const {notifications, pendingRemoval} = form
  const ready = canManage && Array.isArray(channels)
  const {matched, stale} = selection(notifications, ready ? channels : [])
  return <div className="sm:col-span-2 space-y-2 leading-relaxed" data-testid="watch-recipients">
    <p>有权查看这条监控的人员可在「待处理」查看异常。
      {!notifications.length && '未配置外部提醒。'}
    </p>
    {!canManage ? <p className="text-dim">
      {notifications.length > 0 && '当前配置已有外部渠道，保存新版本请联系管理员。'}
      组织提醒渠道由搭建者或管理员维护。
    </p> : channels === 'failed' ? <p className="text-warn">
      暂时无法核对组织渠道。已选配置将保留。
      <button type="button" className="ml-2 text-accent" onClick={() => {
        setChannels(null)
        setAttempt(attempt + 1)
      }}>重新加载渠道</button>
    </p> : !channels ? <p className="text-dim">正在核对可用渠道…</p> : <>
      {channels.length ? <fieldset disabled={!!pendingRemoval} className="space-y-1">
        <legend className="font-medium">异常和恢复时提醒以下组织渠道（可选）</legend>
        {channels.map(c => {
          const index = matched.get(c.id)
          return <label key={c.id} className="flex items-center gap-2">
            <input type="checkbox" checked={index != null} disabled={index == null && stale.length > 0}
              onChange={() => index != null
                ? update({...form, pendingRemoval: [index]})
                : update({...form, notifications: [...notifications, {kind: 'notify_channel', id: c.id, revision: c.revision}]})} />
            <span className="min-w-0 break-words">{c.name} · {NOTIFY_TEXT.formats[c.format] || '组织渠道'}</span>
          </label>
        })}
      </fieldset> : <p className="text-dim">暂无可用渠道。请联系管理员配置并订阅「监控异常与恢复」。</p>}
      {stale.length > 0 && <p className="text-warn">
        {stale.length} 个原有渠道已变更或未经授权，整组不能投递。请移除后重新选择。
        <button className="ml-2 text-accent" type="button" disabled={!!pendingRemoval}
          onClick={() => update({...form, pendingRemoval: stale})}>移除失效渠道</button>
      </p>}
      {notifications.length > 0 && <p className="text-dim">保存和历史回放不会发送提醒。正式启用后，只有通过独立核验、授权仍有效才会外发。</p>}
    </>}
    {pendingRemoval && <div className="space-y-2 rounded-md border border-warn/50 p-3" role="group" aria-label="确认移除提醒渠道">
      <p>将从这份草稿移除 {pendingRemoval.length} 个提醒渠道。保存后，当前生效版本仍保持原配置。</p>
      <div className="flex gap-2">
        <button type="button" className="btn btn-sm"
          onClick={() => update({...form, pendingRemoval: undefined})}>取消移除</button>
        <button type="button" className="btn btn-sm text-warn" onClick={() => update({...form,
          notifications: notifications.filter((_, i) => !pendingRemoval.includes(i)), pendingRemoval: undefined})}>
          确认移除渠道
        </button>
      </div>
    </div>}
  </div>
}
