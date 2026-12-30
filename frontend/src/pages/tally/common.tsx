import { Fragment, type ReactNode, useId } from 'react'
import { AlertTriangle, CalendarDays, Check, ChevronRight, CircleAlert, CircleCheck, CircleDashed,
  CircleUserRound, ClipboardList, Database, FunctionSquare, ShieldCheck } from 'lucide-react'
import { operations, pathLabel, periodText, short, type Data, type Plan, type Release } from './api'
import { StatusPill } from './ui/primitives'

export function ErrorLine({ message }: { message?: string }) {
  return message ? <div className="tg-error" role="alert"><AlertTriangle size={16} aria-hidden /><span>{message}</span></div> : null
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="tg-field"><span>{label}</span>{children}</label>
}

export function Table({ title, headers, children }: { title: string; headers: string[]; children: ReactNode }) {
  const id = useId()
  return <div tabIndex={0} className="tg-table" role="region" aria-labelledby={id}>
    <table className="tg-data-table">
      <caption id={id} className="sr-only">{title}</caption>
      <thead><tr>{headers.map((h, i) => <th scope="col" key={i}>{h}</th>)}</tr></thead>
      <tbody>{children}</tbody>
    </table>
  </div>
}

const RESTRICTED_KEYS = new Set(['source_pins', 'payload', 'full_partitions'])
const EVENT_CONTAINERS = new Set(['events', 'support', 'contradict', 'windows', 'responses', 'probes'])

export function isRestrictedKey(key: string) {
  return /^private_/i.test(key) || RESTRICTED_KEYS.has(key)
}

export function hasRestrictedPath(path: string) {
  return path.split(/[.[\]]+/).some(seg => seg.length > 0 && isRestrictedKey(seg))
}

export function maskRestrictedPath(path: string) {
  return path.replace(/[^.[\]]+/g, seg => (isRestrictedKey(seg) ? '[受限字段]' : seg))
}

function isEventLike(obj: Record<string, unknown>) {
  return 'coordinate' in obj && (
    'event_id' in obj || 'known_at' in obj || 'start' in obj || 'end' in obj || 'asset' in obj || 'status' in obj || 'id' in obj
  )
}

export function screenDisclosure(value: unknown, contextKey?: string): { value: unknown; masked: boolean } {
  let masked = false
  const visit = (node: unknown, parentKey?: string, inEvents = false): unknown => {
    if (node == null || typeof node !== 'object') return node
    if (Array.isArray(node)) {
      const nextEvents = inEvents || (parentKey != null && EVENT_CONTAINERS.has(parentKey))
      return node.map(item => visit(item, undefined, nextEvents))
    }
    const record = node as Record<string, unknown>
    const dropCoordinate = inEvents || isEventLike(record)
    const out: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(record)) {
      if (isRestrictedKey(k) || (k === 'coordinate' && dropCoordinate)) {
        masked = true
        continue
      }
      out[k] = visit(v, k, inEvents || EVENT_CONTAINERS.has(k))
    }
    return out
  }
  return { value: visit(value, contextKey, false), masked }
}

export function Raw({ title, data }: { title: string; data: unknown }) {
  const { value, masked } = screenDisclosure(data)
  return <details className="tg-raw"><summary>{title}</summary>
    <pre>{JSON.stringify(value, null, 2)}</pre>
    {masked && <p className="tg-meta">已按展示脱敏规则隐去受限内部字段，不影响服务端封存原件。</p>}
  </details>
}

const signs: Record<string, string> = { divide: '÷', multiply: '×', add: '+', subtract: '−' }

export function Definition({ release: r }: { release: Release }) {
  const nodes = { ...r.measures, ...r.formulas }
  return <section className="tg-panel tg-stack tg-definition" aria-label="批准口径">
    <div>
      <div className="tg-line">
        <StatusPill tone="accent" icon={<ShieldCheck size={14} aria-hidden />}>批准口径 · v{r.version}</StatusPill>
        {r.unit && <span className="tg-meta">单位 · {r.unit}</span>}
      </div>
      <h2>{r.name}</h2>
      {r.description && <p>{r.description}</p>}
    </div>
    {r.formula && <div className="tg-formulas">
      <h3><FunctionSquare size={16} aria-hidden /> 计算公式</h3>
      {Object.entries(r.formulas).map(([k, node]) => <div className="tg-equation" key={k}>
        <b>{node.label}</b> = {node.op === 'metric_ref' ? <span>固定版本引用 · {k}</span> :
          node.op === 'constant' ? <span>{node.value ?? '常量'}</span> :
          node.inputs.map((x: string, i: number) => <Fragment key={i}>
            {i > 0 && (signs[node.op] ?? node.op)}<span>{nodes[x]?.label ?? x}</span>
          </Fragment>)}
        {node.op === 'divide' && node.denominator && <small>分母{node.denominator === 'positive' ? '大于 0' : '不为 0'}</small>}
      </div>)}
    </div>}
    <dl className="tg-spec-grid">
      <div><dt>业务总体</dt><dd>{r.population || '—'}</dd></div>
      <div><dt>可选维度</dt><dd>{r.composite ? '预览时核对各输入的公共维度' :
        Object.values(r.dimensions).map(d => d.label).join('、') || '仅总值'}</dd></div>
      <div><dt>执行路径</dt><dd>{r.composite ? '按固定依赖逐项核验' : r.paths.map(p => pathLabel(p.kind)).join('、') || '—'}</dd></div>
      <div><dt>版本依据</dt><dd>{r.basis || '—'}</dd></div>
    </dl>
    <div className="tg-line">
      <StatusPill icon={<CalendarDays size={13} aria-hidden />}>时间口径 · {r.calendar.zone} · {r.calendar.cutoff} 切日</StatusPill>
      <StatusPill icon={<CircleUserRound size={13} aria-hidden />}>负责人 · {r.owner || '—'}</StatusPill>
    </div>
    {r.scalar && <p className="tg-note">仅提供原始标量及合规比较，无法反推分组构成。</p>}
  </section>
}

export function PlanView({ plan }: { plan: Plan }) {
  const ready = plan.status === 'ready'
  const partial = plan.status === 'partial'
  const selected = plan.choices.find(c => c.key === plan.selected)
  return <section className="tg-panel tg-stack tg-plan" aria-label="查询计划">
    <div className="tg-line">
      <h2><ClipboardList size={18} aria-hidden /> 查询计划</h2>
      <StatusPill tone={ready ? 'good' : partial ? 'caution' : 'danger'}
        icon={ready ? <CircleCheck size={14} aria-hidden /> : <CircleAlert size={14} aria-hidden />}>
        {ready ? '可执行' : partial ? '部分材料不足' : '路径受限'}
      </StatusPill>
    </div>
    <div className="tg-windows">
      {Object.entries(plan.windows).map(([key, w]) => <div key={key} data-side={key}>
        <div className="tg-meta"><CalendarDays size={13} aria-hidden /> {key === 'target' ? '本期' : '实际参照'} · {w.zone}</div>
        <b>{periodText(w)}</b>
        <small><time dateTime={w.from}>{w.from.slice(0, 16).replace('T', ' ')}</time> 至 <time dateTime={w.until}>{w.until.slice(0, 16).replace('T', ' ')}</time> 前</small>
      </div>)}
      {plan.reference && <div><div className="tg-meta">批准参照</div><b>{plan.reference.label}</b>
        <small>{periodText(plan.reference.period)} · {plan.reference.revision}</small></div>}
    </div>
    <div className="tg-plan-paths">
      <h3>执行路径</h3>
      {plan.choices.map(c => <div key={c.key} className="tg-path" data-selected={c.key === plan.selected}>
        <div className="tg-line">
          <strong><Database size={14} aria-hidden /> {pathLabel(c.kind)} · {c.key}</strong>
          {c.key === plan.selected && <StatusPill tone="accent" icon={<Check size={12} aria-hidden />}>选中</StatusPill>}
          <span className="tg-meta">{c.queries} 次查询</span>
        </div>
        {[...new Set<string>(c.checks.filter((v: Data) => v.state === 'violated').map((v: Data) => v.message))]
          .map(message => <p key={message} className="tg-warn">{message}</p>)}
        {c.routes?.length > 0 && <details><summary>各期间的条件去向</summary>
          {c.routes.map((x: Data, i: number) => <p key={i}>{x.side === 'target' ? '本期' : '参照期'} · {x.fact}
            <ChevronRight size={12} aria-hidden />{x.constraint.dimension} {x.constraint.op === 'exclude' ? '排除' : '纳入'} {x.constraint.members.join('、')}
            <ChevronRight size={12} aria-hidden />{x.applied_to || '未落实'}</p>)}
        </details>}
      </div>)}
    </div>
    <div><h3>所需材料</h3>
      <ul className="tg-materials">{plan.needs.map(n => {
        const missing = selected?.checks.some((v: Data) => v.operation === n.operation && v.state === 'violated')
        return <li className="tg-need" key={n.operation}>
          <span>{missing ? <CircleAlert size={14} className="tg-warn" aria-label="材料不足" /> :
            <CircleDashed size={14} aria-label="执行时核验" />}
            {operations[n.operation] ?? n.operation}{!n.required && '（可选）'}</span>
          <span>{n.materials.join(' · ')}</span>
        </li>
      })}</ul>
    </div>
    <p className="tg-meta"><ShieldCheck size={14} aria-hidden /> 计划 {short(plan.plan_id)} · 本次预览未读取业务行，执行时重新核对权限和覆盖范围。</p>
  </section>
}
