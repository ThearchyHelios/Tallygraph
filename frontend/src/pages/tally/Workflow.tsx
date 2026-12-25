import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { GitBranch, ShieldCheck } from 'lucide-react'
import { api } from '../../api/client'
import type { GraphSpec } from '../../types'
import { kinds, periodText, read, short, useJob, useRemote, type Data, type Result } from './api'
import { ErrorLine, Field } from './common'

type Draft = { name: string; description: string; graph: GraphSpec }

export function SaveWorkflow({ result }: { result: Result }) {
  const job = useJob(), navigate = useNavigate()
  const r = result.release
  const [report, include] = useState(r.uses.includes('report'))
  const flexible = !result.request.as_of && (!result.request.reference || result.request.reference.kind === 'actual')
  return <details className="tg-panel tg-details">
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
      <p>按本次发布、条件和方法创建草稿。{r.learned ? '固定引用这次封存的观测，不重新读取明细。' : flexible ? '入口可调整开始日，沿用窗口长度和实际参照间隔。' : '沿用原始期间。'}
        运行后需检查终态封存才能打开原件。</p>
      <Field label="工作流名称"><input name="name" className="field" required maxLength={200} defaultValue={r.name + ' · 归因分析'} /></Field>
      {r.uses.includes('report') && <label className="tg-line"><input type="checkbox" checked={report} onChange={e => include(e.target.checked)} />在同一次运行中生成固定报告</label>}
      <ErrorLine message={job.error} />
      <div><button type="submit" className="btn btn-primary" disabled={job.busy}>创建草稿并打开画布</button></div>
    </form>
  </details>
}

export function RunRecords({ runId }: { runId: string }) {
  const { data, error } = useRemote<{ records: Data[] }>('/records?run_id=' + encodeURIComponent(runId))
  return <div className="flex flex-wrap items-center gap-2 border-t px-4 py-2 text-xs">
    <ShieldCheck size={14} aria-hidden /><span>语义原件</span>
    {data?.records.map(x => <Link key={x.id} className="btn btn-xs" to={'/tally/records/' + x.id}>
      {kinds[x.kind]} · {x.name} {x.updated && ' · 有更正或撤回'}
    </Link>)}
    {(error || data?.records.length === 0) && <span>原件未完成封存、已到期或无权读取</span>}
  </div>
}

export function QueryPicker({ value, onChange }: { value: Data; onChange: (v: Data) => void }) {
  const { data, error } = useRemote<{ records: Data[] }>('/records?kind=analysis')
  const job = useJob()
  return <div className="space-y-2">
    <select aria-label="沿用已核验的查询" className="field" value="" disabled={job.busy}
      onChange={e => {
        const uid = e.target.value
        if (uid) void job.run(async () => {
          const draft = await read<Draft>('/records/' + uid + '/workflow')
          const config = draft.graph.nodes.find(n => n.type === 'tally')?.data.config
          if (config?.task) onChange({ ...config.task, start_field: null })
        })
      }}>
      <option value="">从历史分析选取配置</option>
      {data?.records.filter(x => x.owned && !x.updated).map(x => <option key={x.id} value={x.id}>
        {x.name} · {periodText(x.period)} · {short(x.id)}
      </option>)}
    </select>
    {value?.request?.release_id && <div className="text-xs">发布 {short(value.request.release_id)} · {periodText(value.request.period)}</div>}
    <ErrorLine message={error || job.error} />
  </div>
}
