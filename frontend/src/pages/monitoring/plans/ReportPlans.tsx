import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { plansApi, planPath, type ReportPlan } from '../../../api/attributionPlans'

export function ReportPlans({ runId }: { runId: string }) {
  const [results, setResults] = useState<ReportPlan[]>([])
  useEffect(() => {
    let current = true
    void plansApi.byReport(runId).then(res => {
      if (current) setResults(res.plans)
    }).catch(() => {
      if (current) setResults([])
    })
    return () => { current = false }
  }, [runId])
  if (!results.length) return null
  return <section className="space-y-2 rounded-xl border bg-panel p-4 text-xs">
    <h2 className="text-sm font-semibold">关联归因方案</h2>
    {results.map(item => <Link key={item.run_id} data-testid={'report-plan-' + item.id}
      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border p-3 hover:bg-hover"
      to={planPath(item.id) + '?run=' + encodeURIComponent(item.run_id)}>
      <span>{item.title} · v{item.version}</span>
      <span className="ml-auto">{item.status === 'passed' ? '执行通过' : '已阻断'}</span>
      <span className="text-accent">查看当次证据 →</span>
    </Link>)}
  </section>
}
