import type { Data } from './api'
import { executionRows } from './LearnExecution'

export function ExecutionSummary({ rule, label }: { rule: Data; label?: string }) {
  return <>
    {executionRows(rule).map(([title, value]) => <p key={title}>
      {title}　<bdi style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{value}</bdi>
    </p>)}
    {label && <p className="tg-meta">提议说明，仅供对照　<bdi>{label}</bdi></p>}
  </>
}
