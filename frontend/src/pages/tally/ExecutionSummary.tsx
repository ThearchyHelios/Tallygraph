import type { Data } from './api'
import { executionRows } from './LearnExecution'
import { StatusPill } from './ui/primitives'

export function ExecutionSummary({ rule, label }: { rule: Data; label?: string }) {
  return <div className="tg-gov-execution">
    <dl aria-label="实际执行条件">
      {executionRows(rule).map(([title, value]) => <div key={title}>
        <dt><StatusPill tone={title === '实收' || title === '应报' ? 'accent' : 'neutral'}>{title}</StatusPill></dt>
        <dd><bdi>{value}</bdi></dd>
      </div>)}
    </dl>
    {label && <p className="tg-meta">提议说明，仅供对照　<bdi>{label}</bdi></p>}
  </div>
}
