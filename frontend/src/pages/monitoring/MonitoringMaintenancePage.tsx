import { useEffect, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { atLeast, useAuth } from '../../store/auth'
import { cronOf, freqOf } from '../../lib/freq'
import {
  getWatchDefaults, saveWatchDefaults, overview, previewDrafts, saveDrafts,
  type Defaults, type WatchDefaults, type Overview, type Health, type Preview,
} from '../../api/monitoringMaintenance'
import { MonitoringLayout } from './MonitoringLayout'
import { budget, summary } from './watchPreferences'

type Edit = Parameters<typeof previewDrafts>[0]

function fields(form: HTMLFormElement): Defaults {
  const result: Defaults = {}
  const data = new FormData(form)
  const time = String(data.get('time') || '')
  if (time) result.cron = cronOf({...freqOf('0 8 * * *'), preset: 'daily', time})
  const timezone = String(data.get('timezone') || '').trim()
  if (timezone) result.timezone = timezone
  for (const key of Object.keys(budget) as (keyof typeof budget)[]) {
    const raw = data.get(key)
    if (raw) result[key] = Number(raw)
  }
  return result
}

function Settings({current = {}}: {current?: Defaults}) {
  return <div className="my-3 grid grid-cols-2 gap-3 lg:grid-cols-5">
    <label>每天检查时间<input name="time" type="time" className="field mt-1 w-full"
      defaultValue={current.cron ? freqOf(current.cron).time : ''} /></label>
    <label>时区<input className="field mt-1 w-full" name="timezone" placeholder="Asia/Shanghai"
      defaultValue={current.timezone} /></label>
    {(Object.keys(budget) as (keyof typeof budget)[]).map(k => <label key={k}>{budget[k]}上限
      <input type="number" min={k === 'max_seconds' ? 5 : k === 'max_queries' ? 1 : 0}
        max={k === 'max_seconds' ? 300 : undefined} name={k} defaultValue={current[k]} className="field mt-1 w-full" />
    </label>)}
  </div>
}

function status(row: Health) {
  const notes = []
  if (row.definition_drifted) notes.push('指标版本已变化')
  if (row.quality_blocked_count) notes.push('数据检查未通过 ' + row.quality_blocked_count + ' 次')
  if (row.followup_count) notes.push(row.followup_count + ' 件待处理')
  if (!row.healthy && !notes.length) notes.push('检查运行或数据更新')
  if (row.state === 'paused') notes.push('已暂停')
  if (row.state === 'archived') notes.push('已归档')
  if (row.state === 'shadow') notes.push('试运行中')
  if (!row.active_version && row.state === 'draft') notes.push('尚未启用')
  if (row.active_version && row.latest_version !== row.active_version) notes.push('有其他版本可核对')
  if (!row.notifications) notes.push('草稿未设外部通知')
  return notes.join(' · ') || '近期检查正常'
}

export function MonitoringMaintenancePage() {
  const me = useAuth(s => s.me)
  const [defaults, setDefaults] = useState<WatchDefaults>()
  const [data, setData] = useState<Overview>()
  const [selection, select] = useState<string[]>([])
  const [review, setReview] = useState<{edit: Edit; preview: Preview}>()
  const [pending, setPending] = useState<Defaults>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [params] = useSearchParams()
  const [onlyIssues, setOnlyIssues] = useState(params.get('issues') === '1')
  const [filtering, setFiltering] = useState(false)
  const [search, setSearch] = useState('')
  const [useDefaults, setUseDefaults] = useState(false)
  const refresh = async () => {
    select([])
    setReview(undefined)
    setPending(undefined)
    const [pref, list] = await Promise.all([getWatchDefaults(), overview(search, onlyIssues)])
    setDefaults(pref)
    setData(list)
  }
  const act = async (doIt: () => Promise<void>) => {
    setBusy(true)
    setError('')
    setMessage('')
    try { await doIt() } catch (e) {
      setError(e instanceof Error ? e.message : '未能完成，请刷新核对当前状态。')
    } finally { setBusy(false) }
  }
  useEffect(() => { void act(refresh) }, [])
  useEffect(() => {
    if (!filtering) return
    const controller = new AbortController()
    const timer = window.setTimeout(async () => {
      try {
        const list = await overview(search, onlyIssues, null, controller.signal)
        if (!controller.signal.aborted) setData(list)
      } catch (e) {
        if (!controller.signal.aborted) setError(e instanceof Error ? e.message : '查询失败，请刷新清单。')
      } finally {
        if (!controller.signal.aborted) setFiltering(false)
      }
    }, 220)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [search, onlyIssues, filtering])
  const show = (edit: Edit) => act(async () => {
    setReview(undefined)
    setReview({edit, preview: await previewDrafts(edit)})
  })
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const settings = fields(event.currentTarget)
    const targets = data!.items.filter(row => selection.includes(row.id)).map(({id, revision}) => ({id, revision}))
    void show({targets, settings, defaults_revision: useDefaults ? defaults!.revision : undefined})
  }
  const changed = review?.preview.items.filter(item => item.changed).length ?? 0
  const selectRows = (ids: string[]) => { select(ids); setReview(undefined) }
  const filter = (q: string, issues: boolean) => {
    selectRows([])
    setError('')
    setMessage('')
    setSearch(q)
    setOnlyIssues(issues)
    setFiltering(true)
    setData(old => old && {...old, items: [], next_cursor: null, receipts: []})
  }
  return <MonitoringLayout title="监控维护" subtitle="集中核对运行状态和草稿，线上版本保持不变"
    actions={<button className="btn btn-sm" disabled={busy || filtering} onClick={() => void act(refresh)}>刷新清单</button>}>
    <div className="mx-auto max-w-5xl space-y-4 text-sm" data-maintenance="">
      {error && <p role="alert" className="rounded border border-danger p-3 text-danger">{error}</p>}
      {message && <p role="status" className="rounded border bg-panel p-3 text-accent">{message}</p>}
      {defaults && data && <fieldset disabled={busy} className="min-w-0 space-y-4">
        <details className="rounded-xl border bg-panel p-4" data-defaults="">
          <summary className="cursor-pointer">组织默认值 · {summary(defaults.settings)}</summary>
          <p className="mt-2 text-xs text-dim">仅在新建或批量调整时主动选用。{defaults.updated_by && '最近修改人 ' + defaults.updated_by}</p>
          {atLeast(me, 'admin') && <form key={defaults.revision} onChange={() => setPending(undefined)}
            onSubmit={e => {e.preventDefault(); setPending(fields(e.currentTarget))}}>
            <Settings current={defaults.settings} />
            {defaults.settings.cron && freqOf(defaults.settings.cron).preset !== 'daily' &&
              <p>原默认值为自定义周期。保存时请核对是否改为每天检查。</p>}
            <button className="btn btn-sm">预览组织设置</button>
            {pending && <div className="mt-3 space-y-2">
              <p>{summary(pending, defaults.settings)}</p>
              <button type="button" className="btn btn-sm btn-primary" onClick={() => void act(async () => {
                setDefaults(await saveWatchDefaults(defaults.revision, pending))
                setPending(undefined)
                setReview(undefined)
                setMessage('已保存组织默认值，已有监控未改变。')
              })}>确认保存默认值</button>
            </div>}
          </form>}
        </details>
        <section className="rounded-xl border bg-panel p-4">
          <div className="mb-2 flex flex-wrap items-center gap-3">
            <h2 className="font-medium">监控清单 · 已选 {selection.length} 项</h2>
            <input className="field" aria-label="搜索所有可见监控" maxLength={320} placeholder="按名称或负责人筛选"
              value={search} onChange={e => filter(e.target.value, onlyIssues)} />
            <label><input type="checkbox" checked={onlyIssues} onChange={e => filter(search, e.target.checked)} /> 只看需处理</label>
          </div>
          {data.items.map(i => <div key={i.id} className="flex flex-wrap items-center justify-between gap-2 border-t py-3">
            <label className="flex min-w-0 items-start gap-3">
              <input type="checkbox" className="mt-1" checked={selection.includes(i.id)}
                disabled={i.state === 'archived' || (!selection.includes(i.id) && selection.length >= 50)}
                onChange={e => selectRows(e.target.checked ? [...selection, i.id] : selection.filter(id => id !== i.id))}/>
              <span className="break-words">{i.name} · {i.owner || '本地'} · {i.active_version ? '线上版本 ' + i.active_version : '无线上版本'}
                <span className="mt-1 block text-xs text-dim">{status(i)} · 最近检查 {i.last_checked_at ? new Date(i.last_checked_at).toLocaleString() : '暂无'}</span>
                <span className="mt-1 block text-xs text-dim">草稿 · {summary(i.draft)}</span>
              </span>
            </label>
            <div className="flex gap-2">
              {!!i.followup_count && <Link className="btn btn-xs" to={'/monitoring/incidents?watch_id=' + i.id}>待处理</Link>}
              {i.latest_version > 0 && <Link className="btn btn-xs" to={'/monitoring/watches/' + i.id + '/replay'}>回放核对</Link>}
              {i.state !== 'archived' && <Link className="btn btn-xs" to={'/monitoring/watches?edit=' + i.id}>查看草稿</Link>}
            </div>
          </div>)}
          {filtering && <p className="my-3 text-dim" role="status">正在查询全部可见监控…</p>}
          {!filtering && !error && !data.items.length && <p className="my-3 text-dim">没有匹配的可见监控。</p>}
          {data.next_cursor && <button className="btn btn-sm" onClick={() => void act(async () => {
            const next = await overview(search, onlyIssues, data.next_cursor)
            setData({...next, items: [...data.items, ...next.items]})
          })}>加载更多</button>}
        </section>
        <form data-batch="" className="rounded-xl border bg-panel p-4" onSubmit={submit} onChange={() => setReview(undefined)}>
          <h2 className="font-medium">调整所选草稿</h2>
          <p className="my-2 text-xs text-dim">留空沿用原值。填写检查时间会切换为每天检查，数据更新触发与通知、阈值、比较范围保持原样。</p>
          {Object.keys(defaults.settings).length > 0 && <label><input type="checkbox" checked={useDefaults}
            onChange={e => setUseDefaults(e.target.checked)} /> 先采用组织默认值，再应用下方填写的内容</label>}
          <Settings />
          <button className="btn btn-sm btn-primary" disabled={!selection.length}>预览草稿差异</button>
        </form>
        {!!data.receipts.length && <details className="rounded-xl border bg-panel p-4">
          <summary className="cursor-pointer">我的批量记录</summary>
          {data.receipts.map(r => <p key={r.id} className="my-2">{new Date(r.at).toLocaleString()} · {r.count} 条
            {r.available ? <button className="btn btn-sm ml-3" onClick={() => void show({undo: r.id})}>预览撤销</button> :
              <span className="ml-2 text-xs text-dim">已撤销或有后续修改</span>}</p>)}
        </details>}
        {review && <section data-review="" className="space-y-3 rounded-xl border border-accent bg-panel p-4">
          <h2 className="font-medium">{'undo' in review.edit ? '撤销' : '修改'} {changed} 条草稿</h2>
          {review.preview.items.map(i => <div key={i.id}>
            <b>{i.name}</b> · {i.scope} · 每轮约 {i.checks} 次检查 · 通知渠道 {i.notifications} 个
            <p className="mt-1 text-xs text-dim">{summary(i.after, i.before)}</p>
            {i.kept_model_budget && <p className="mt-1 text-xs">保留原有 AI 调用上限，批量调整不会开启 AI。</p>}
          </div>)}
          <p>只保存草稿。逐条生成版本、回放并启用后，线上规则才会改变。若有人已修改草稿，整批停止。</p>
          <button className="btn btn-sm btn-primary" disabled={!changed} onClick={() => void act(async () => {
            const saved = await saveDrafts(review.edit, review.preview.confirm)
            setMessage('已保存 ' + saved.saved + ' 条草稿，线上版本未改变。')
            await refresh()
          })}>确认保存草稿</button>
          <button className="btn btn-sm ml-2" onClick={() => setReview(undefined)}>取消</button>
        </section>}
      </fieldset>}
    </div>
  </MonitoringLayout>
}
