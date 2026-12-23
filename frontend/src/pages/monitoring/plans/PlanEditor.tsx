import { useState } from 'react'
import { ArrowDown, ArrowUp, Calculator, GitBranch, Layers, ListChecks, Plus, Search, Trash2 } from 'lucide-react'
import clsx from 'clsx'
import type { NodeKind, PlanMetric, PlanNode } from '../../../api/attributionPlans'
import { confirmDialog } from '../../../components/ui'
import { conditions, describeNode, directions, focus, kindNames, metricLabel, operations, ordered, unitOfChange } from './tree'

const icons = { formula: Calculator, dimension: Layers, hypothesis: Search, investigation: ListChecks }
const hints: Record<NodeKind, string> = {
  formula: '用已定义的指标还原主指标，试运行时核对两期数值。',
  dimension: '按一个维度查看各组变化。同一笔业务在不同维度下的贡献不能相加。',
  hypothesis: '记录业务经验，指定能支持或反驳它的证据。同期变化不能独立证明原因。',
  investigation: '按条件安排下一步核实工作。未接入证据时，可留给业务人员复核。',
}

interface EditorProps {
  nodes: PlanNode[]
  root: PlanMetric
  metrics: PlanMetric[]
  update: (nodes: PlanNode[]) => void
}

export function PlanEditor({ nodes, root, metrics, update }: EditorProps) {
  const [active, setActive] = useState('')
  const rows = ordered(nodes)
  const selected = rows.find(r => r.node.id === active)
  const current = selected?.node
  const children = ordered(nodes, active)
  const height = Math.max(0, ...children.map(c => c.depth))
  const parents = rows.filter(({ node, depth }) =>
    node.id !== active && !children.some(c => c.node.id === node.id) && depth + height < 5)
  const siblings = nodes.filter(n => (n.parent_id || '') === (current?.parent_id || ''))
  const index = siblings.findIndex(n => n.id === active)
  function change(next: Partial<PlanNode>) {
    const updated = nodes.map(n => n.id === active ? { ...n, ...next } : n)
    update(ordered(updated).map(r => r.node))
  }
  function move(step: number) {
    if (!current) return
    const target = siblings[index + step]
    const swapped = nodes.map(n => n.id === active ? target : n.id === target.id ? current : n)
    update(ordered(swapped).map(r => r.node))
  }
  function add(kind: NodeKind) {
    const id = 'n' + crypto.getRandomValues(new Uint32Array(2)).join('_')
    const label = kindNames[kind] + ' ' + (nodes.length + 1)
    const node: PlanNode = { id, label, kind, parent_id: current?.id || '' }
    const next = [...nodes, node]
    update(ordered(next).map(r => r.node))
    setActive(id)
  }
  async function remove() {
    if (!current) return
    const ok = await confirmDialog({
      title: `移除「${current.label}」？`,
      body: children.length ? `将同时移除下方 ${children.length} 项内容。保存草稿前可通过重新加载撤销本次编辑。` : '仅移除草稿中的这一项，不会更改已发布版本。',
      confirmLabel: '移除', danger: true,
    })
    if (!ok) return
    update(nodes.filter(n => n.id !== active && !children.some(c => c.node.id === n.id)))
    setActive(current.parent_id || '')
  }
  return <>
    <section className="min-w-0 rounded-xl border bg-panel p-4">
      <header className="mb-3 flex items-center justify-between gap-2">
        <h2 className="flex items-center gap-2 text-sm font-semibold"><GitBranch size={15} />归因结构</h2>
        <span className="tnum text-2xs text-dim">{nodes.length} / 32 项</span>
      </header>
      <button type="button" className={clsx('w-full rounded-lg border p-3 text-left', !current ? 'border-accent bg-accent-soft' : 'bg-elev hover:border-line-strong')}
        data-testid="plan-root" aria-pressed={!current} onClick={() => setActive('')}>
        <span className="text-2xs text-dim">主指标</span>
        <span className="block break-words text-sm font-semibold">{metricLabel(root)}</span>
      </button>
      {rows.map(({ node, depth }) => {
        const Icon = icons[node.kind]
        return <div key={node.id} style={{ marginLeft: (depth - 1) * 15 }} className="relative ml-1 border-l pb-1 pl-3 pt-1">
          <span aria-hidden className="absolute left-0 top-6 w-3 border-t" />
          <button type="button" data-testid={'plan-node-' + node.id} aria-pressed={current?.id === node.id}
            onClick={() => setActive(node.id)}
            className={clsx('flex w-full items-start gap-2 rounded-lg border p-2.5 text-left', current?.id === node.id ? 'border-accent bg-accent-soft' : 'bg-elev hover:border-line-strong')}>
            <Icon className="mt-0.5 shrink-0 text-accent" size={15}/>
            <span className="min-w-0 break-words">
              <span className="block text-2xs text-dim">{kindNames[node.kind]}{node.condition && node.condition !== 'always' && ' · ' + conditions[node.condition] + '时'}</span>
              <span className="my-0.5 block font-medium">{node.label || '未命名'}</span>
              <span className="block text-2xs text-dim">{describeNode(node, nodes, root, metrics)}</span>
            </span>
          </button>
        </div>
      })}
      <p className="mb-2 mt-4 break-words text-xs text-dim">
        {nodes.length >= 32 ? '方案最多包含 32 项。' : selected?.depth === 5 ? '当前已是第五层。选择上方层级可继续添加。' :
          <>在「{current?.label || root.name}」下添加</>}
      </p>
      <div className="grid grid-cols-2 gap-2">
        {(Object.keys(kindNames) as NodeKind[]).map(kind =>
          <button type="button" className="btn justify-center" disabled={nodes.length >= 32 || selected?.depth === 5}
            key={kind} data-testid={'plan-add-' + kind} onClick={() => add(kind)}>
            <Plus size={13}/>{kindNames[kind]}
          </button>)}
      </div>
      {current && <button type="button" className="btn btn-ghost btn-sm mt-2" onClick={() => setActive('')}>返回主指标，添加并列分析</button>}
    </section>
    <section className="min-w-0 space-y-3 rounded-xl border bg-panel p-4">
      {current ? <>
        <header className="flex items-center justify-between gap-2">
          <h2 className="text-sm font-semibold">{kindNames[current.kind]}</h2>
          <div className="flex gap-1">
            <button type="button" className="btn btn-sm" title="同层上移" aria-label="同层上移" disabled={index < 1}
              data-testid="plan-up" onClick={() => move(-1)}><ArrowUp size={13}/></button>
            <button type="button" className="btn btn-sm" title="同层下移" aria-label="同层下移" disabled={index >= siblings.length - 1}
              data-testid="plan-down" onClick={() => move(1)}><ArrowDown size={13}/></button>
            <button type="button" className="btn btn-sm btn-danger" data-testid="plan-remove" onClick={remove}><Trash2 size={13}/>移除</button>
          </div>
        </header>
        <p className="text-dim">{hints[current.kind]}</p>
        <label className="block">分析项名称
          <input className="field mt-1" value={current.label} maxLength={120} data-testid="plan-node-label" onChange={e => change({ label: e.target.value })}/>
        </label>
        <label className="block">上级
          <select className="field mt-1" data-testid="plan-node-parent" value={current.parent_id || ''}
            onChange={e => change({ parent_id: e.target.value })}>
            <option value="">主指标 · {root.name}</option>
            {parents.map(({ node, depth }) => <option key={node.id} value={node.id}>{'　'.repeat(depth - 1)}{node.label}</option>)}
          </select>
        </label>
        <NodeRules key={current.id} node={current} nodes={nodes} root={root} metrics={metrics} change={change}/>
      </> : <>
        <h2 className="text-sm font-semibold">业务规则与证据</h2>
        {root.description && <p className="break-words rounded-lg border bg-elev p-3">{root.description}</p>}
        <p className="text-dim">选中分析项后可调整规则和顺序。选择主指标可添加并列分析。</p>
        {(Object.keys(kindNames) as NodeKind[]).map(kind => {
          const Icon = icons[kind]
          return <div key={kind} className="flex gap-2 border-t pt-3">
            <Icon size={15} className="shrink-0 text-dim"/>
            <div><p className="font-medium">{kindNames[kind]}</p><p className="mt-1 text-dim">{hints[kind]}</p></div>
          </div>
        })}
      </>}
    </section>
  </>
}

function NodeRules({ node, nodes, root, metrics, change }: Omit<EditorProps, 'update'> & {
  node: PlanNode
  change: (next: Partial<PlanNode>) => void
}) {
  const selected = focus(node, nodes, root, metrics)
  const inherited = focus({ ...node, metric_key: '' }, nodes, root, metrics)
  const parent = nodes.find(n => n.id === node.parent_id)
  const allowed = [inherited?.key, ...(parent?.kind === 'formula' ? parent.operands || [] : []), parent?.evidence_key]
  const relation = node.kind === 'hypothesis' || node.kind === 'investigation'
  const op = node.operation || 'sum'
  const operands = [...(node.operands || [])]
  while (operands.length < 2) operands.push('')
  const more = op === 'sum' || op === 'product'
  function metricOptions(current?: string, options = metrics) {
    return <>
      {current && !options.some(m => m.key === current) && <option value={current}>原指标不可用</option>}
      {options.map(m => <option key={m.key} value={m.key}>{metricLabel(m)}</option>)}
    </>
  }
  return <>
    <label className="block">分析指标
      <select className="field mt-1" data-testid="plan-node-metric" value={node.metric_key || ''}
        onChange={e => change({ metric_key: e.target.value, dimension: '' })}>
        <option value="">沿用上级 · {inherited?.name || '待核对'}</option>{metricOptions(node.metric_key, metrics.filter(m => allowed.includes(m.key)))}
      </select>
    </label>
    {node.kind === 'dimension' && <label className="block">比较维度
      <select className="field mt-1" data-testid="plan-node-dimension" value={node.dimension || ''}
        onChange={e => change({ dimension: e.target.value })}>
        <option value="">请选择维度</option>
        {node.dimension && !selected?.dimensions.some(d => d.key === node.dimension) &&
          <option value={node.dimension}>原维度不可用，请重新选择</option>}
        {selected?.dimensions.map(d => <option key={d.key} value={d.key}>{d.label || d.key}</option>)}
      </select>
      {!selected?.dimensions.length && <span className="mt-1 block text-warn">该指标暂无可用维度，请先在建模中补充。</span>}
    </label>}
    {node.kind === 'formula' && <>
      <label className="block">计算方式
        <select className="field mt-1" data-testid="plan-node-operation" value={op}
          onChange={e => change({ operation: e.target.value as PlanNode['operation'] })}>
          {Object.entries(operations).map(([key, label]) =>
            <option key={key} disabled={operands.length > 2 && ['difference', 'ratio'].includes(key)} value={key}>{label}</option>)}
        </select>
      </label>
      {operands.map((key, i) => <div className="flex items-end gap-1" key={i}>
        <label className="block min-w-0 flex-1">{op === 'ratio' ? (i ? '分母' : '分子') :
          op === 'difference' ? (i ? '减去' : '起始值') : '构成指标 ' + (i + 1)}
          <select className="field mt-1" data-testid={'plan-node-operand-' + i} value={key}
            onChange={e => change({ operands: operands.map((v, index) => index === i ? e.target.value : v) })}>
            <option value="">请选择指标</option>{metricOptions(key, metrics.filter(m => m.key !== selected?.key))}
          </select>
        </label>
        {operands.length > 2 && <button type="button" className="btn" aria-label={'移除构成指标 ' + (i + 1)}
          onClick={() => change({ operands: operands.filter((_, index) => i !== index) })}><Trash2 size={14}/></button>}
      </div>)}
      {more && operands.length < 8 &&
        <button type="button" className="btn btn-sm" onClick={() => change({ operands: [...operands, ''] })}>添加构成指标</button>}
      <p className="break-words rounded-md bg-elev p-2 text-dim">{selected?.name} = {describeNode(node, nodes, root, metrics)}</p>
    </>}
    <label className="block">{relation ? (node.kind === 'hypothesis' ? '业务经验' : '核查方法') : '业务说明'}
      <textarea className="field mt-1" rows={2} maxLength={600} data-testid="plan-node-description"
        value={node.description || ''} onChange={e => change({ description: e.target.value })}/>
    </label>
    {relation && <>
      <label className="block">证据指标
        <select className="field mt-1" data-testid="plan-node-evidence" value={node.evidence_key || ''}
          onChange={e => change({ evidence_key: e.target.value, evidence_direction: 'any' })}>
          <option value="">由业务人员核实</option>{metricOptions(node.evidence_key, metrics.filter(m => node.kind !== 'hypothesis' || m.key !== selected?.key))}
        </select>
      </label>
      {node.evidence_key && <label className="block">预期的证据变化
        <select className="field mt-1" data-testid="plan-node-direction" value={node.evidence_direction || 'any'}
          onChange={e => change({ evidence_direction: e.target.value as PlanNode['evidence_direction'] })}>
          {Object.entries(directions).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      </label>}
    </>}
    <label className="block">什么情况能反驳这一判断？
      <textarea rows={2} maxLength={400} className="field mt-1" data-testid="plan-node-countercheck"
        placeholder="写下需要额外核对的例外情况或对照证据"
        value={node.countercheck || ''} onChange={e => change({ countercheck: e.target.value })}/>
    </label>
    <div className="flex gap-2">
      <label className="min-w-0 flex-1">执行条件
        <select className="field mt-1" data-testid="plan-node-condition" value={node.condition || 'always'}
          onChange={e => change({ condition: e.target.value as PlanNode['condition'], threshold: 0 })}>
          {Object.entries(conditions).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      </label>
      {node.condition && node.condition !== 'always' &&
        <label className="min-w-0 flex-1">至少（{unitOfChange(selected)}）
          <input key={node.condition} type="number" min={0} step="any" className="field mt-1" data-testid="plan-node-threshold"
            value={node.threshold ?? ''} placeholder="0" onChange={e => change({ threshold: e.target.value ? Number(e.target.value) : undefined })}/>
        </label>}
    </div>
    {node.source && <blockquote className="break-words rounded border-l-2 border-accent bg-elev p-2 text-dim">原始依据 · {node.source}</blockquote>}
  </>
}
