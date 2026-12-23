import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { businessDefinitions, type BusinessDefinition, type DefinitionSummary } from '../api/businessDefinitions'
import { monitoringApi, type MonitoringWatch } from '../api/monitoring'
import { getWatchDefinition } from '../api/watchDefinition'
import { Modal, Spinner } from '../components/ui'
import { useAtLeast } from '../store/auth'
import { definitionLabel } from './ledger/DefinitionGuide'

const actions = {
  maintain: ['修改口径', '核对原定义，可以请助手生成建议，再按权限提交或发布。'],
  newMetric: ['创建指标', '在建模中完善需求并选择资料。完成核对和发布前，指标不会上线。'],
  watch: ['新建监控', '选择要跟踪的指标，在监控中核对范围、规则与检查时间。'],
  adjust: ['调整监控', '选择已有监控，在编辑页逐项核对变化。这里只会带入原话。'],
  plan: ['编制归因方案', '选择要解释的指标，再核对已有方案或另建草稿。'],
  disable: ['申请停用', '先核对引用和影响。提交申请后仍需审核与明确执行。'],
  restore: ['申请恢复', '从已执行的停用申请选择原记录，重新核对并申请恢复。'],
  delete: ['申请删除', '删除一经执行无法恢复。若只是暂时不用，建议申请停用。'],
} as const
export type BusinessTask = keyof typeof actions
export type TaskPrompt = {task?: BusinessTask; text: string}

// Suggestions only. No action, model call or mutation runs on keyword detection.
export function proposeTask(input: string): BusinessTask | undefined {
  const text = input.normalize('NFKC').trim()
  if (/^(?:为什么|为何|是否|如果|能否|怎么|怎样|如何|谁|不要|别|有没有)|[?？]$|多少|几条|什么时候|哪些|谁改|不想|无需|不能|不用|不要|请勿|不必|暂不|不需要|并非|别再|取消申请/.test(text)) return
  const directive = text.replace(/^(?:请|麻烦|帮我|我想|我要|给我|申请|需要|能不能|\s)+/, '')
  const metric = /口径|指标|定义|语义/.test(directive)
  if (/归因方案|归因规则|归因体系/.test(directive) && /建|改|调整|编制|设计|维护|配置/.test(directive)) return 'plan'
  if (/监控|告警|预警|跟踪|提醒/.test(directive)) {
    if (/修改|调整|改成|改为|改到|调到|更改|设为/.test(directive)) return 'adjust'
    if (/创建|新建|设置|新增|每天|每周|每月|持续|^监控|^跟踪|提醒我/.test(directive)) return 'watch'
    return
  }
  if (!metric && /(?:业务)?负责人/.test(directive) && /改为|改成|更换|换成|调整为/.test(directive)) return 'maintain'
  if (!metric) return
  if (/^(?:恢复|重新启用|启用)|(?:指标|口径).{0,15}(?:恢复使用|重新启用)/.test(directive)) return 'restore'
  if (/^(?:停用|暂停|下线)|(?:指标|口径).{0,15}(?:停用|下线)/.test(directive)) return 'disable'
  if (/^删除|(?:指标|口径).{0,15}删除/.test(directive)) return 'delete'
  if (/^新建|^创建|^新增|^增加一个|^定义一个/.test(directive)) return 'newMetric'
  if (/修改|更新|维护|调整|改为|改成|更改|改一下|补充|改下/.test(directive)) return 'maintain'
}

type Props = {
  prompt: TaskPrompt
  chosen?: BusinessDefinition
  sources: string[]
  close: () => void
  ask: () => void
}

export function ChatTasks({prompt, chosen, sources, close, ask}: Props) {
  const builder = useAtLeast('builder')
  const [task, setTask] = useState(prompt.task)
  const [items, setItems] = useState<DefinitionSummary[]>()
  const [selected, setSelected] = useState<BusinessDefinition>()
  const [watches, setWatches] = useState<MonitoringWatch[]>()
  const [cursor, setCursor] = useState<string>()
  const [watch, setWatch] = useState<MonitoringWatch>()
  const [query, setQuery] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const navigate = useNavigate()
  const direct = task === 'restore' || task === 'newMetric'
  const tracking = task === 'watch' || task === 'adjust' || task === 'plan'
  const permitted = task !== 'plan' || builder
  const text = prompt.text
  const normalize = (v: string) => v.normalize('NFKC').toLocaleLowerCase()
  const names = (item: DefinitionSummary) => [item.name, ...item.aliases].filter(Boolean).map(normalize)
  const match = (item: DefinitionSummary) => names(item).some(n => normalize(text).includes(n))
  const filtered = items?.filter(i => [i.caption, ...names(i)].some(n => normalize(n).includes(normalize(query))))
    .sort((a, b) => Number(match(b)) - Number(match(a)))
  useEffect(() => {
    let active = true
    if (!task || direct || !permitted) return
    setBusy(true)
    businessDefinitions.index(sources).then(({items: index}) => {
      if (!active) return
      const rows = chosen ? index.filter(i => i.ref === chosen.ref) : index
      if (chosen && !rows.length) throw new Error()
      setItems(rows)
    }).catch(() => {
      if (active) setError('所选口径已变化或无法读取，请返回重新选择。')
    }).finally(() => { if (active) setBusy(false) })
    return () => { active = false }
  }, [task, chosen, sources, direct, permitted])

  async function choose(item: DefinitionSummary, next?: string) {
    setBusy(true)
    setError('')
    try {
      const result = await businessDefinitions.describe(sources, [item.ref])
      const current = result.items.find(i => i.ref === item.ref)
      if (!current) throw new Error()
      if (tracking && !current.can_monitor) {
        setError('这份口径不支持独立跟踪或归因，请选择有明确业务日期和使用权限的指标。')
        return
      }
      if (task === 'adjust') {
        const metric = await getWatchDefinition(current.ref)
        const page = await monitoringApi.listWatches({metric_key: metric.metric_key, limit: 50, cursor: next})
        setWatches(old => [...(next ? old ?? [] : []), ...page.items.filter(w => w.state !== 'archived')])
        setCursor(page.next_cursor || undefined)
      }
      setSelected(current)
    } catch {
      setError('无法核对当前指标或监控，请重新选择。')
    } finally { setBusy(false) }
  }

  function proceed() {
    if (!task || !permitted || !direct && !selected || task === 'adjust' && !watch) return
    const ref = encodeURIComponent(selected?.ref || '')
    const routes: Record<BusinessTask, string> = {
      maintain: '/metrics?action=maintain&ref=' + ref,
      newMetric: '/modeling?create=1',
      disable: '/metrics?action=request&operation=disable&ref=' + ref,
      delete: '/metrics?action=request&operation=delete&ref=' + ref,
      restore: '/metrics?action=request&operation=restore',
      watch: '/monitoring/watches?create=1&definition=' + ref,
      adjust: '/monitoring/watches?edit=' + encodeURIComponent(watch?.id ?? ''),
      plan: '/monitoring/plans?definition=' + ref,
    }
    close()
    navigate(routes[task], {state: {requirement: text, definitionRef: selected?.ref, watchRevision: watch?.revision}})
  }

  function reset() {
    setSelected(undefined)
    setWatch(undefined)
    setCursor(undefined)
    setWatches(undefined)
    setError('')
  }
  return <Modal open onClose={close} title={task ? actions[task][0] : '办理业务'} width={560}>
    <div className="space-y-3 text-sm" data-chat-task={task ?? 'pick'}>
      {text && <p className="max-h-24 overflow-y-auto break-words rounded bg-soft p-3">{text}</p>}
      {!task ? <div className="grid gap-2 sm:grid-cols-2">
        {(Object.keys(actions) as BusinessTask[]).filter(k => k !== 'plan' || builder).map(k =>
          <button className="btn btn-sm" key={k} onClick={() => setTask(k)}>{actions[k][0]}</button>)}
      </div> : <>
        <p>{permitted ? actions[task][1] : '归因方案由搭建者维护。你可以从问数结果中选择指标并排查变化原因。'}</p>
        {!direct && permitted && !selected && items && <>
          {!chosen && <input className="field w-full" aria-label="搜索要操作的指标" value={query}
            placeholder="按名称、别名或来源搜索" onChange={e => setQuery(e.target.value)}/>}
          <p className="text-xs text-dim">请确认要操作的指标，名称相同也可能采用不同口径。</p>
          <div className="max-h-52 divide-y overflow-y-auto rounded border">
            {filtered?.map(i => <button className="block w-full break-words p-2 text-left hover:bg-hover"
              key={i.ref} data-target-kind={i.kind} disabled={busy} onClick={() => void choose(i)}>
              <b>{i.name}</b> · {definitionLabel(i)}
              {match(i) && <span className="ml-2 text-xs text-accent">原话提到</span>}
            </button>)}
            {!filtered?.length && <p className="p-2">当前范围没有可选的指标。</p>}
          </div>
        </>}
        {selected && <div className="rounded border p-3 text-xs">
          <b>{selected.name} · {definitionLabel(selected)}</b>
          <p className="mt-1">{[selected.calculation, selected.inclusion, selected.date_basis].filter(Boolean).join(' · ')}</p>
          <button className="btn btn-xs mt-2" onClick={reset} disabled={busy}>重新选择</button>
        </div>}
        {watches && <div className="max-h-48 space-y-1 overflow-y-auto">
          {!watches.length && <p>未找到可编辑的监控。</p>}
          {watches.map(w => <label className="block cursor-pointer rounded border p-2" key={w.id}>
            <input type="radio" name="watch" checked={watch?.id === w.id} onChange={() => setWatch(w)} />
            {' '}{w.name} · {w.owner || '本地'} · {w.active_version ? '生效版本 ' + w.active_version : '未生效'}
          </label>)}
          {cursor && selected && <button className="btn btn-xs" disabled={busy}
            onClick={() => void choose(selected, cursor)}>加载更多监控</button>}
        </div>}
        {busy && <Spinner size={14}/>}
        {error && <p role="alert" className="text-danger">{error}</p>}
        <div className="flex flex-wrap gap-2">
          <button className="btn btn-sm btn-primary" disabled={busy || !permitted || (!direct && !selected) || (task === 'adjust' && !watch)}
            onClick={proceed}>继续核对</button>
          <button className="btn btn-sm" disabled={busy} onClick={() => {reset(); setTask(undefined); setQuery(''); setItems(undefined)}}>选择其他操作</button>
        </div>
      </>}
      <div className="flex justify-end gap-2 border-t pt-2">
        {text && <button className="btn btn-xs" onClick={ask}>仅作为问题发送</button>}
        <button className="btn btn-xs" onClick={close}>返回输入框</button>
      </div>
    </div>
  </Modal>
}
