import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowRight, GitBranch, History, ShieldCheck } from 'lucide-react'
import { api } from '../../api/client'
import type { GraphSpec } from '../../types'
import { kinds, periodText, read, short, useJob, useRemote, type Data, type Result } from './api'
import { ErrorLine, Field } from './common'
import { StatusPill } from './ui/primitives'

type Draft = { name: string; description: string; graph: GraphSpec }

export function SaveWorkflow({ result }: { result: Result }) {
  const job = useJob(), navigate = useNavigate()
  const r = result.release
  const [report, include] = useState(r.uses.includes('report'))
  const flexible = !result.request.as_of && (!result.request.reference || result.request.reference.kind === 'actual')
  return <details className="tg-panel tg-details tg-ops-disclosure">
    <summary><GitBranch size={15} aria-hidden /> 在画布复用本次分析</summary>
    <form className="tg-stack" method="post" action="/api/workflows" onSubmit={e => {
      e.preventDefault()
      const name = String(new FormData(e.currentTarget).get('name') || '').trim()
      void job.run(async () => {
        const draft = await read<Draft>('/records/' + result.id + '/workflow?report=' + report)
        const wf = await api.workflows.create({ ...draft, name })
        navigate('/studio/' + wf.id)
      })
    }}>
      <div className="tg-line">
        <StatusPill tone="accent">{r.learned ? '固定观测' : flexible ? '可调整开始日' : '固定期间'}</StatusPill>
        <span>{r.name} · v{r.version} · {periodText(result.request.period)}</span>
      </div>
      <p>按本次发布、条件和方法创建草稿。{r.learned ? '固定引用这次封存的观测，不重新读取明细。' : flexible ? '入口可调整开始日，沿用窗口长度和实际参照间隔。' : '沿用原始期间。'}</p>
      <Field label="工作流名称"><input name="name" className="field" required maxLength={200} defaultValue={r.name + ' · 归因分析'} /></Field>
      {r.uses.includes('report') && <label className="tg-pick"><input type="checkbox" checked={report} onChange={e => include(e.target.checked)} />在同一次运行中生成固定报告</label>}
      <ErrorLine message={job.error} />
      <div className="tg-action-bar tg-ops-footer">
        <p>运行后需检查终态封存才能打开原件。</p>
        <button type="submit" className="btn btn-primary" disabled={job.busy}>创建草稿并打开画布<ArrowRight size={14} aria-hidden /></button>
      </div>
    </form>
  </details>
}

// The run view and canvas can load without the Tally page or its styles.
export function RunRecords({ runId }: { runId: string }) {
  const { data, error } = useRemote<{ records: Data[] }>('/records?run_id=' + encodeURIComponent(runId))
  return <div className="flex min-w-0 flex-wrap items-center gap-2 border-t bg-panel px-4 py-2.5 text-xs">
    <span className="inline-flex items-center gap-1.5 font-medium text-dim"><ShieldCheck size={15} aria-hidden />语义原件</span>
    {data?.records.map(x => <Link key={x.id} className="inline-flex min-w-0 items-center gap-2 rounded-lg border bg-elev px-2 py-1.5 hover:bg-hover"
      to={'/tally/records/' + x.id}>
      <span className="wrap-anywhere">{kinds[x.kind]} · {x.name}</span>
      {x.updated ? <span className="shrink-0 rounded-full bg-warn/10 px-2 py-0.5 text-warn">有更正或撤回</span>
        : <span className="shrink-0 rounded-full bg-ok/10 px-2 py-0.5 text-ok">已封存</span>}
      <ArrowRight size={13} aria-hidden />
    </Link>)}
    {!data && !error && <span role="status">正在读取原件…</span>}
    {(error || data?.records.length === 0) && <span className="text-faint">原件未完成封存、已到期或无权读取</span>}
  </div>
}

export function QueryPicker({ value, onChange }: { value: Data; onChange: (v: Data) => void }) {
  const { data, error } = useRemote<{ records: Data[] }>('/records?kind=analysis')
  const job = useJob()
  const choices = data?.records.filter(x => x.owned && !x.updated)
  return <div className="min-w-0 space-y-2 rounded-lg border bg-elev p-2.5 text-xs">
    <div className="flex items-center gap-1.5 font-medium text-dim">
      <History size={14} aria-hidden />沿用已核验的查询
    </div>
    <select aria-label="沿用已核验的查询" className="field min-w-0" value="" disabled={job.busy || !choices?.length}
      onChange={e => {
        const uid = e.target.value
        if (uid) void job.run(async () => {
          const draft = await read<Draft>('/records/' + uid + '/workflow')
          const config = draft.graph.nodes.find(n => n.type === 'tally')?.data.config
          if (config?.task) onChange({ ...config.task, start_field: null })
        })
      }}>
      <option value="">{choices?.length === 0 ? '暂无可复用的分析' : '从历史分析选取配置'}</option>
      {choices?.map(x => <option key={x.id} value={x.id}>
        {x.name} · {periodText(x.period)} · {short(x.id)}
      </option>)}
    </select>
    {value?.request?.release_id && <div className="flex flex-wrap items-center gap-1.5 text-dim">
      <span className="rounded-full bg-accent-soft px-2 py-0.5 text-accent">发布 {short(value.request.release_id)}</span>
      {periodText(value.request.period)}
    </div>}
    <ErrorLine message={error || job.error} />
  </div>
}
