import { useState } from 'react'
import type { FormEvent } from 'react'
import type { Receipt } from './ScenarioDecision'

export type ScenarioSheet = {
  id: string
  decision?: Receipt
  baseline: { numerator: number; denominator: number; display: string; model_ref: { version: string } }
  revision: number
  state: string
  actor: string
  valid_until: string
  changed: string[]
  inputs: {
    assumption: string
    priority: string
    costs?: Record<string, string>
    resources: { option: string; id: string; quantity: number; exclusive_group?: string }[]
  }
  control: { owner: string; source: string; maximum: number; step: number }
  result: {
    goal: {
      target: string
      required_increment: number
      required_total: number
      reachable: boolean
      shortfall: number
    }
    options: {
      id: string
      title: string
      increment: number
      value: string | null
      delta_pp: string | null
      cost: string | null
      risk: string
      shortfall: number
      feasible: boolean
      meets_target: boolean
      violations: string[]
      deduplicated: number
    }[]
    sensitivity: { lower: string; upper: string; step_pp: string }
    unknowns: string[]
  }
}

const field = 'field mt-1 w-full'
const priorities: Record<string, string> = { undecided: '暂不指定', quantity: '达成目标', minimum_change: '减少调整', cost: '降低投入' }
const fields: Record<string, string> = {
  control_id: '可控量依据', low: '保守增量', high: '积极增量', target: '目标', priority: '优先项',
  assumption: '假设', costs: '成本', resources: '资源', valid_until: '期限', model_ref: '模型',
}
const states: Record<string, string> = {
  expired: '已过期', disabled: '推演已停用', superseded: '历史修订',
  needs_revalidation: '依据已变更，需重算', discussion: '仅供讨论', ready: '可提交决定',
}

export function CompareForm({ submit }: { submit: (data: object) => void }) {
  const [rows, setRows] = useState<number[]>([])
  function compare(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const read = (name: string) => String(data.get(name) ?? '').trim()
    const costs = Object.fromEntries(['unit_price', 'currency', 'period', 'basis', 'source']
      .map(name => [name, read(name)]).filter(([,v]) => v))
    submit({
      low: Number(read('low')), high: Number(read('high')), target: read('target'),
      priority: read('priority'), assumption: read('assumption'), costs: Object.keys(costs).length ? costs : null,
      resources: rows.map(i => ({
        id: read('resource'+i), option: read('plan'+i), quantity: Number(read('quantity'+i)),
        exclusive_group: read('group'+i) || null,
      })),
    })
  }
  return (
    <form onSubmit={compare} className="space-y-3 border-t pt-3">
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <label>保守增量（件）<input className={field} required type="number" name="low" min="1" /></label>
        <label>积极增量（件）<input className={field} required type="number" name="high" min="1" /></label>
        <label>至少达到（%）<input className={field} required type="number" name="target" min="0" max="100" step="0.000001" /></label>
        <label>优先项<select className={field} name="priority">
          {Object.entries(priorities).map(([key,v]) => <option key={key} value={key}>{v}</option>)}
        </select></label>
      </div>
      <label className="block">成立前提<input className={field} required name="assumption" maxLength={500} /></label>
      <details>
        <summary className="cursor-pointer">可选成本与资源约束</summary>
        <p className="my-2 text-xs text-dim">成本按增量件数乘单价。信息不全时只比较业务结果。同一方案按资源编号去重，互斥组内仅允许一项。</p>
        <div className="grid gap-2 sm:grid-cols-3">
          <label>每件单价<input name="unit_price" className={field} type="number" step="0.0001" min="0" /></label>
          <label>三位币种代码<input name="currency" className={field} pattern="[A-Z]{3}" placeholder="如 CNY" /></label>
          <label>适用期间<input name="period" className={field} /></label>
          <label>成本口径<input name="basis" className={field} /></label>
          <label>成本依据<input name="source" className={field} /></label>
        </div>
        {rows.map(i => <div key={i} className="my-2 grid gap-2 sm:grid-cols-5">
          <label>方案<select className={field} name={'plan'+i}><option value="low">保守</option><option value="high">积极</option></select></label>
          <label>资源编号<input className={field} required name={'resource'+i} /></label>
          <label>分配件数<input className={field} required type="number" name={'quantity'+i} min="1" /></label>
          <label>互斥组<input className={field} name={'group'+i} /></label>
          <button type="button" className="btn btn-sm" onClick={() => setRows(rows.filter(x => x !== i))}>移除资源</button>
        </div>)}
        <button type="button" className="btn btn-sm mt-2" disabled={rows.length >= 64}
          onClick={() => setRows([...rows, (rows.at(-1) ?? 0) + 1])}>添加资源</button>
      </details>
      <button type="submit" className="btn btn-sm btn-primary">计算并保存方案修订</button>
    </form>
  )
}

export function Comparison({ sheet }: { sheet: ScenarioSheet }) {
  const { inputs, result: { goal, options, sensitivity, unknowns } } = sheet
  return (
    <section aria-label="条件试算结果" className="space-y-3 rounded-lg border p-3">
      <h3 className="font-semibold">方案修订 {sheet.revision} · {sheet.decision && sheet.state === 'ready' ? '已提交决定' : states[sheet.state]} · {sheet.actor}</h3>
      <p className="break-words">{inputs.assumption} · 优先项「{priorities[inputs.priority]}」· 有效至 {new Date(sheet.valid_until).toLocaleString('zh-CN')}</p>
      <p className="text-xs text-dim">本次调整　{sheet.changed.map(k => fields[k]).join('、') || '输入未变'}。三项方案分别比较，增量不可相加。</p>
      <div className="grid gap-2 sm:grid-cols-3">
        {options.map(item => (
          <div key={item.id} className="space-y-1 rounded-lg border bg-bg p-3 tabular-nums">
            <div className="text-dim">{item.title} · +{item.increment} 件</div>
            <strong className="text-lg">{item.value == null ? '超出总量' : item.value + '%'}</strong>
            {item.delta_pp != null && <span className="ml-2 text-xs">+{item.delta_pp} pp</span>}
            <p>{!item.feasible ? '不可行' : item.meets_target ? '达到目标' : '距目标还差 ' + item.shortfall + ' 件'}</p>
            {item.violations.map(v => <p key={v} className="text-xs text-[var(--err)]">{v}</p>)}
            {item.deduplicated > 0 && <p>已排除 {item.deduplicated} 条重复资源</p>}
            <p className="text-xs">投入　{item.cost == null ? '成本未知' : item.cost + ' ' + inputs.costs?.currency}</p>
            <p className="text-xs text-dim">{item.risk}</p>
          </div>
        ))}
      </div>
      <p>目标 {goal.target}% 需净数量至少 {goal.required_total} 件，按步长需增加 {goal.required_increment} 件。
        {!goal.reachable ? '受业务上限约束，目标不可达，还差 ' + goal.shortfall + ' 件。' : '在已声明假设下可达。'}</p>
      <p>假设范围 {sensitivity.lower}% 至 {sensitivity.upper}%。每调整 {sheet.control.step} 件，变化约 {sensitivity.step_pp} pp。</p>
      <p className="text-xs text-dim">{unknowns.join(' ')}</p>
      <details>
        <summary className="cursor-pointer">复算依据</summary>
        <p>模型 v{sheet.baseline.model_ref.version} · 100 ×（{sheet.baseline.numerator} + 增量）÷ {sheet.baseline.denominator}，零干预 {sheet.baseline.display}%</p>
        <p className="break-words">{sheet.control.owner} · {sheet.control.source} · 上限 {sheet.control.maximum} 件</p>
        {inputs.costs && <p>{Object.values(inputs.costs).filter(Boolean).join(' · ')}</p>}
        {inputs.resources.map((r,i) => <p key={i}>{r.option === 'low' ? '保守' : '积极'} · {r.id} · {r.quantity} 件 · {r.exclusive_group || '无互斥组'}</p>)}
      </details>
    </section>
  )
}
