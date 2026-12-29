import { type ReactNode, useId } from 'react'
import { AlertTriangle, Check, ChevronRight, Database, ShieldCheck } from 'lucide-react'
import { operations, pathLabel, periodText, short, type Data, type Plan, type Release } from './api'

export function ErrorLine({ message }: { message?: string }) {
  return message ? <div className="tg-error" role="alert"><AlertTriangle size={15} aria-hidden />{message}</div> : null
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="tg-field"><span>{label}</span>{children}</label>
}

export function Table({ title, headers, children }: { title: string; headers: string[]; children: ReactNode }) {
  const id = useId()
  return <div tabIndex={0} className="tg-table" role="region" aria-labelledby={id}>
    <table>
      <caption id={id} className="sr-only">{title}</caption>
      <thead><tr>{headers.map(h => <th scope="col" key={h}>{h}</th>)}</tr></thead>
      <tbody>{children}</tbody>
    </table>
  </div>
}

export function Raw({ title, data }: { title: string; data: unknown }) {
  return <details className="tg-raw"><summary>{title}</summary><pre>{JSON.stringify(data, null, 2)}</pre></details>
}

export function Definition({ release: r }: { release: Release }) {
  const nodes = { ...r.measures, ...r.formulas }
  const signs: Record<string, string> = { divide: ' ÷ ', multiply: ' × ', add: ' + ', subtract: ' − ' }
  return <div className="tg-stack">
    <div><div className="tg-meta">批准口径 · v{r.version}</div>
      <h2>{r.name}</h2><p>{r.description || r.basis}</p></div>
    {r.formula && <div className="tg-flow">
      {Object.entries(r.formulas).map(([k, node]) => <div key={k}>
        <b>{node.label}</b><span>=</span>{node.op === 'metric_ref' ? '固定版本引用 · ' + k : node.op === 'constant' ? node.value :
          node.inputs.map((x: string) => nodes[x]?.label ?? x).join(signs[node.op])}
        {node.op === 'divide' && <small>分母{node.denominator === 'positive' ? '大于 0' : '不为 0'}</small>}
      </div>)}
    </div>}
    <dl className="tg-grid-list">
      <dt>业务总体</dt><dd>{r.population}</dd>
      <dt>时间口径</dt><dd>{r.calendar.zone} · {r.calendar.cutoff} 切日</dd>
      <dt>可选维度</dt><dd>{r.composite ? '预览时核对各输入的公共维度' : Object.values(r.dimensions).map(d => d.label).join('、') || '仅总值'}</dd>
      <dt>执行路径</dt><dd>{r.composite ? '按固定依赖逐项核验' : r.paths.map(p => pathLabel(p.kind)).join('、')}</dd>
      <dt>负责人</dt><dd>{r.owner}</dd>
      <dt>版本依据</dt><dd>{r.basis}</dd>
    </dl>
    {r.scalar && <p className="tg-note">仅提供原始标量及合规比较，无法反推分组构成。</p>}
  </div>
}

export function PlanView({ plan }: { plan: Plan }) {
  const ready = plan.status === 'ready'
  return <section className="tg-panel tg-stack">
    <div className="tg-line">
      <h2>查询计划</h2>
      <span className={ready ? 'tg-pill good' : 'tg-pill caution'}>
        {ready ? '可执行' : plan.status === 'partial' ? '部分材料不足' : '路径受限'}
      </span>
    </div>
    <div className="tg-periods">
      {Object.entries(plan.windows).map(([key, w]) => <div key={key}>
        <div className="tg-meta">{key === 'target' ? '本期' : '实际参照'} · {w.zone}</div>
        <b>{periodText(w)}</b><small>{w.from.slice(0, 16).replace('T', ' ')} 至 {w.until.slice(0, 16).replace('T', ' ')} 前</small>
      </div>)}
      {plan.reference && <div><div className="tg-meta">批准参照</div><b>{plan.reference.label}</b>
        <small>{periodText(plan.reference.period)} · {plan.reference.revision}</small></div>}
    </div>
    <div>
      {plan.choices.map(c => <div key={c.key} className="tg-path">
        <div className="tg-line">
          <strong><Database size={14} aria-hidden /> {pathLabel(c.kind)} · {c.key}</strong>
          {c.key === plan.selected && <span className="tg-pill"><Check size={12} aria-hidden /> 选中</span>}
          <span className="tg-meta">{c.queries} 次查询</span>
        </div>
        {[...new Set<string>(c.checks.filter((v: Data) => v.state === 'violated').map((v: Data) => v.message))]
          .map(message => <p key={message} className="tg-warn">{message}</p>)}
        {c.routes.length > 0 && <details><summary>各期间的条件去向</summary>
          {c.routes.map((x: Data, i: number) => <p key={i}>{x.side === 'target' ? '本期' : '参照期'} · {x.fact}
            <ChevronRight size={12} aria-hidden />{x.constraint.dimension} {x.constraint.op === 'exclude' ? '排除' : '纳入'} {x.constraint.members.join('、')}
            <ChevronRight size={12} aria-hidden />{x.applied_to || '未落实'}</p>)}
        </details>}
      </div>)}
    </div>
    <div><h3>所需材料</h3>{plan.needs.map(n => <div className="tg-need" key={n.operation}>
      <span>{operations[n.operation]}{!n.required && '（可选）'}</span><span>{n.materials.join(' · ')}</span>
    </div>)}</div>
    <p className="tg-meta"><ShieldCheck size={14} aria-hidden /> 计划 {short(plan.plan_id)} · 本次预览未读取业务行，执行时重新核对权限和覆盖范围。</p>
  </section>
}
