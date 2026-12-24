import { useEffect, useState } from 'react'
import { CornerDownRight, GitCompareArrows, Layers, Search } from 'lucide-react'
import { change, fmt, metric, numeric, operations, send, type Data, type Point, type Release, type Result } from './api'
import { ErrorLine, Raw, Table } from './common'

export function Summary({ result }: { result: Result }) {
  const r = result.release, c = result.analysis?.comparison
  const points = Object.values(result.observations)
  const target = c ? result.observations[c.target] : points.find(x => x.side === 'target') || points[0]
  if (!target) return null
  return <div className="tg-summary">
    <div><span>本期 · {target.window.start}</span><strong>{metric(target.parent.value, r)}</strong></div>
    {c && <>
      <div><span>{c.kind === 'actual' ? '参照期 · ' + result.observations[c.reference]?.window.start :
        result.plan?.reference?.label ?? '批准参照'}</span><strong>{metric(c.base, r)}</strong></div>
      <div><span>{c.label}</span><strong className={c.favorability > 0 ? 'tg-positive' : c.favorability < 0 ? 'tg-negative' : ''}>
        {change(c.value)} <small>{c.unit}</small></strong></div>
    </>}
  </div>
}

const memberLabels: Record<string, string> = { enter: '进入', exit: '退出', no_exposure: '无暴露' }
const methods: Record<string, string> = { 'formula.integral/1': '多项式积分', 'formula.shapley/1': '精确 Shapley',
  'formula.lmdi/1': '对数平均', 'additive/1': '加和分解', 'ratio.midpoint/1': '中点对称法', 'ratio.entry_net/1': '进退单列法' }

function Bars({ items, unit }: { items: { label: string; value: string }[]; unit: string }) {
  const max = Math.max(...items.map(v => Math.abs(numeric(v.value))), 0.00000001)
  return <div className="tg-bars">
    {items.map(({ label, value }, i) => {
      const v = numeric(value)
      return <div key={i} className="tg-bar">
        <span>{label}</span><div aria-hidden className="tg-axis">
          <i className={v >= 0 ? 'up' : 'down'} style={{ width: Math.min(50, 50 * Math.abs(v / max)) + '%' }} />
        </div><b>{change(value)} <small>{unit}</small></b>
      </div>
    })}
  </div>
}

export function Breakdown({ view, r }: { view: Data; r: Release }) {
  const isRatio = Boolean(view.components), formula = Boolean(view.players)
  const [size, expand] = useState(100)
  const rows: Data[] = view.rows
  const entries = view.method === 'ratio.entry_net/1'
  const nodes = { ...r.measures, ...r.formulas }
  const label = (row: Data) => formula ? row.label : row.labels.join(' · ')
  const values = isRatio ? [
    { label: '组内表现', value: view.totals.rate }, { label: '构成变化', value: view.totals.mix },
    ...(entries ? [{ label: '进入与退出', value: view.totals.entry }] : []),
  ] : rows.slice(0, 12).map(row => ({ label: label(row), value: row.net }))
  return <div className="tg-stack">
    <div className="tg-line"><h3>{isRatio ? '组内表现与构成变化' : formula ?
      (view.players === 'underlying' ? '底层基础量' : '直接因子') : '各组贡献'}</h3>
      <span className="tg-meta">{methods[view.method] ?? view.method}</span></div>
    <Bars items={values} unit={view.unit} />
    {isRatio && <p>按{view.groups.map((k: string) => r.dimensions[k]?.label).join(' × ')}分组，以{r.measures[view.components[1]]?.label}计算权重。两期的公共中心为 {metric(view.center, r)}。</p>}
    {formula && <p>每个共享输入同步替换。此视角单独核对总差，不能再与维度贡献相加。</p>}
    <Table title="逐项贡献与核算" headers={[formula ? '因子' : '成员', '参照', '本期',
      ...(isRatio ? ['组内项', '结构项', ...(entries ? ['进退'] : [])] : []), '净贡献']}>
      {rows.slice(0, size).map((row, i) => {
        const factor = nodes[row.key]
        const factorPct = formula && (factor?.unit === '%' || (factor?.op === 'divide' && !factor.unit && r.format === 'percent'))
        const show = (v: string) => formula ? fmt(v, factorPct ? '%' : factor?.unit, false, 5, factorPct) : metric(v, r)
        return <tr key={i}>
          <th scope="row">{label(row)}{memberLabels[row.membership] && <small> · {memberLabels[row.membership]}</small>}</th>
          <td>{show(row.base)}{isRatio && <small>{row.amounts[0]} / {row.amounts[1]} · 权重 {fmt(row.weights[0], '%', false, 2, true)}</small>}</td>
          <td>{show(row.target)}{isRatio && <small>{row.amounts[2]} / {row.amounts[3]} · 权重 {fmt(row.weights[1], '%', false, 2, true)}</small>}</td>
          {isRatio && <><td>{change(row.rate)}</td><td>{change(row.mix)}</td>{entries && <td>{change(row.entry)}</td>}</>}
          <td><b>{change(row.net)}</b></td>
        </tr>
      })}
    </Table>
    {rows.length > size && <button className="tg-link" onClick={() => expand(size + 100)}>查看更多（共 {rows.length} 项）</button>}
    {view.offset != null && <p className="tg-meta">正向合计 {change(view.positive, view.unit)} · 负向合计 {change(view.negative, view.unit)} · 相互抵消 {fmt(view.offset, view.unit)}</p>}
    <p className="tg-meta">按原始精度核对 · 合计 {change(view.total, view.unit)} · 未分配 {fmt(view.unassigned)} · 数值残差 {view.numeric_error}</p>
    <Raw title="核对方法、原始分量与引用" data={view} />
  </div>
}

function Joint({ view, result }: { view: Data; result: Result }) {
  const [checked, setChecked] = useState<string[]>([])
  const [union, setUnion] = useState<Data>()
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    setError(''); setUnion(undefined)
    if (checked.length > 0) send<Data>('/records/' + result.id + '/overlap', { ids: checked })
      .then(v => { if (active) setUnion(v) }).catch(e => { if (active) setError(e.message) })
    return () => { active = false }
  }, [checked, result.id])
  const r = result.release
  return <div className="tg-stack">
    <h3>多维群体排查</h3>
    <p>按对整体的净贡献绝对值排序。勾选群体，可用同一批联合格核对交集和并集。</p>
    <div className="tg-meta">{view.complete ? '搜索完成' : '预算已达，仅展示已查范围'} · 已查 {view.visited} 个组合 ·
      低于支持量 {view.unsupported} 项 · 截止位另有 {view.cutoff_ties} 项并列</div>
    <ErrorLine message={error} />
    <div role="status">{union ? <div className="tg-union">
      <span>已选 {checked.length} 项</span><b>并集 {change(union.union, view.unit)}</b>
      {checked.length > 1 && <span>共同交集 {change(union.intersection, view.unit)}</span>}
      <span>未覆盖 {change(union.uncovered, view.unit)}</span>
    </div> : <p className="tg-meta">{checked.length ? '正在核对交集…' : '选择两项或多项查看去重结果。'}</p>}</div>
    <Table title="组合排查" headers={['候选群体', '两期支持量', '本组自身变化', '对整体贡献']}>
      {view.candidates.map((item: Data) => <tr key={item.id}>
        <th scope="row">
          <label className="tg-pick"><input type="checkbox" name="candidate" checked={checked.includes(item.id)}
            onChange={e => setChecked(e.target.checked ? [...checked, item.id] : checked.filter(x => x !== item.id))} />
            {item.labels.join(' · ')}</label>
        </th>
        <td>{item.support.join(' → ')}</td>
        <td>{change(item.local.delta)} <small>{metric(item.local.base, r)} → {metric(item.local.target, r)}</small>
          {item.local.issues?.map((why: string) => <small key={why}>{why}</small>)}</td>
        <td><b>{change(item.global)}</b></td>
      </tr>)}
    </Table>
    {!view.candidates.length && <p>没有满足当前方向和最小支持量的群体。</p>}
  </div>
}

export function StateTable({ point, r, proof }: { point: Point; r: Release; proof?: Data }) {
  const keys = Object.keys(point.parent.states ?? {})
  const [limit, setLimit] = useState(100)
  return <div className="tg-stack">
    <div className="tg-line"><h3>{point.window.start} · 原始构成</h3>
      <span className="tg-meta">{point.parent_origin === 'workflow_scalar' ? '固定工作流标量' : '按有效事实独立汇总'}</span></div>
    <Table title="原始分量" headers={['范围', ...keys.map(k => r.measures[k]?.label ?? k), r.name]}>
      {[point.parent, ...point.cells.slice(0, limit)].map((row, i) => <tr key={i}>
        <th scope="row">{i === 0 ? '总体' : row.labels.join(' · ')}</th>
        {keys.map(k => <td key={k}>{fmt(row.states[k].value, r.measures[k]?.unit, false, 6)}</td>)}
        <td>{metric(row.value, r)}</td>
      </tr>)}
    </Table>
    {proof && <div className="tg-note">
      <b>{proof.count} 组重新汇总为 {metric(proof.output, r)}，与从有效事实直接计算的总体一致。</b>
      {keys.map(k => {
        const state = proof.states[k]
        return state?.method === 'distinct' ? <p key={k}>{r.measures[k]?.label ?? k} 合并成员集合时去掉了 {state.duplicates_removed} 次重复计入。</p> : null
      })}
    </div>}
    {point.cells.length > limit && <button className="tg-link" onClick={() => setLimit(limit + 100)}>继续查看（共 {point.cells.length} 组）</button>}
  </div>
}

export function Views({ result }: { result: Result }) {
  const analysis = result.analysis!
  const keys = Object.keys(analysis.views)
  const withdrawn = new Set<string>(result.validity?.invalidated ?? [])
  const [tab, select] = useState(keys.find(k => !withdrawn.has(k)) ?? 'states')
  const view = analysis.views[tab]
  const proofs = analysis.claims.find(c => c.kind === 'C03')?.payload.rollups
  const points = Object.values(result.observations)
  return <section className="tg-panel tg-stack">
    <div className="tg-tabs" role="group" aria-label="切换分析视角">
      {[...keys, 'states'].map(k => <button type="button" key={k} aria-pressed={tab === k} onClick={() => select(k)}>
        {k === 'C08' ? <Search size={14} aria-hidden /> : k === 'states' ? <Layers size={14} aria-hidden /> : <GitCompareArrows size={14} aria-hidden />}
        {operations[k] || '原始构成'}{withdrawn.has(k) && ' · 已失效'}
      </button>)}
    </div>
    {withdrawn.has(tab) ? <div className="tg-note">所选视角已失效，只能查阅历史内容。
      <Raw title="查看更正前的原始结果" data={view} /></div>
      : tab === 'states' ? points.map(p => <StateTable key={p.id} point={p} r={result.release} proof={proofs?.[p.id]} />)
      : tab === 'C08' ? <Joint view={view} result={result} /> : <Breakdown view={view} r={result.release} />}
    {!!analysis.checks.some(c => c.state !== 'satisfied') && <div className="tg-note">
      {analysis.checks.filter(c => c.state !== 'satisfied').map(c => <p key={c.operation}>
        <CornerDownRight size={12} aria-hidden /><b>{operations[c.operation]}</b>　{c.message}</p>)}
    </div>}
  </section>
}
