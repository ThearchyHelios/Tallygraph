import type {
  TallyAnalysisPlanV3, TallyAxisDiscoveryResult, TallyCommonWatermarkClosure,
  TallyMetricDag, TallyMultiDimSearchResult, TallyResultV2,
} from '@agentlab/sdk'
import { change, fmt, operations, periodText, short } from './api'
import { Table } from './common'
import { BudgetMeters, CancellationTornado, MetricDagGraph } from './charts'
import { hasCompleteWatermark } from './charts/MetricDagGraph'
import { StatusPill } from './ui/primitives'

export const goals = {
  read: '核对原值', compare: '比较两期', locate_drivers: '定位变化来源',
  formula_decompose: '分解公式', multi_dim_discover: '多维排查', restate: '跨版重述',
}
const methods: Record<string, string> = {
  read: '读取总值', grouped_read: '读取分组', rollup: '核对汇总', compare: '比较两期',
  additive: '加和分解', ratio: '比率分解', integral: '乘积积分', lmdi: '对数平均分解',
  shapley: 'Shapley 分配', linked_shapley: '联动因子分配', member_drilldown: '分组下钻',
  joint_discovery: '联合维度排查', bitemporal_restate: '双时间重述',
}
const instant = (v?: string | null) => v ? new Date(v).toISOString().replace('.000Z', 'Z') : '未闭合'

function Watermarks({ closure: w, dag, name }: {
  closure: TallyCommonWatermarkClosure; dag: TallyMetricDag; name: string
}) {
  const label = (id: string) => dag.nodes.find(n => n.release_id === id)?.name || short(id)
  const local = w.parent_has_local_facts
  const incomplete = !hasCompleteWatermark(w, dag)
  return <div className="tg-stack">
    <div className="tg-line">
      <h3>{name} · {periodText(w.period)}</h3>
      <StatusPill tone={incomplete ? 'caution' : 'good'}>最低保障 {w.minimum_achieved_level}</StatusPill>
    </div>
    {incomplete ? <div className="tg-warn" role="alert">
      <strong>共同水位未闭合</strong>
      <p>无法确认所有输入已同步至同一时点。{w.incomplete_watermarks.map(label).join('、')}</p>
    </div> : <p className="tg-note">最早闭合水位　<strong>{instant(w.common_watermark)}</strong></p>}
    <Table title={name + '依赖水位'} headers={['输入', '保障', '闭合水位（UTC）', '原值']}>
      {local && <tr><th scope="row">父指标本地事实</th>
        <td>{w.parent_local_achieved_level ?? '待核实'}</td><td>{instant(w.parent_local_watermark)}</td><td>—</td></tr>}
      {w.dependencies.map(d => <tr key={d.release_id}><th scope="row">{label(d.release_id)} · v{d.version}</th>
        <td>{d.achieved_level}</td><td>{instant(d.latest_closed_watermark)}</td>
        <td title={d.parent_total}>{fmt(d.parent_total, d.unit, false, 4, d.unit === '%')}</td></tr>)}
    </Table>
  </div>
}

type Evidence = Pick<TallyResultV2, 'dag' | 'watermark_closure' | 'reference_watermark_closure' |
  'analysis_plan' | 'axis_discovery' | 'search' | 'reused_child_aliases'> & {
  analysis?: Pick<TallyResultV2['analysis'], 'claims'>
}

export function ClaimLimits({ analysis, assurance = [] }: { analysis?: { claims?: { limit?: string | null }[] }; assurance?: string[] }) {
  const claims = analysis?.claims?.map(c => c.limit) ?? []
  const limits = [...new Set([...claims, ...assurance].map(s => s?.trim()).filter(Boolean))]
  if (!limits.length) return null
  return <aside className="tg-note tg-stack" aria-label="解读限制">
    <strong>解读限制</strong>
    {limits.map(limit => <p key={limit}>{limit}</p>)}
  </aside>
}

function Dependencies({ value, dag, preview }: { value: Evidence; dag: TallyMetricDag; preview: boolean }) {
  const releases = new Map(dag.nodes.map(n => [n.release_id, n.name + ' · v' + n.version]))
  return <section className="tg-panel tg-stack" aria-label="指标依赖与闭合水位">
    <h2>固定版本依赖</h2>
    <MetricDagGraph dag={dag} closure={value.watermark_closure} reusedAliases={value.reused_child_aliases} preview={preview} />
    <details className="tg-details"><summary>查看逐项引用关系</summary>
      <ol className="tg-dependencies">{[...dag.nodes].reverse().map(n =>
        <li key={n.release_id}>
          <strong>{releases.get(n.release_id)}</strong>
          {n.has_local_facts && <span className="tg-meta">含本地事实</span>}
          {Object.entries(n.references).map(([node, child]) =>
            <span key={node} className="tg-pick">{node} → {releases.get(child)}
              {value.reused_child_aliases?.[n.release_id + ':' + node] === child && <b>已复用</b>}
            </span>)}
        </li>)}</ol>
    </details>
    {value.watermark_closure ? <Watermarks closure={value.watermark_closure} dag={dag} name="本期" />
      : preview ? <p>执行后核对每项输入的保障与闭合水位。</p>
        : <p className="tg-warn" role="alert">缺少共同水位凭据，无法确认闭合。</p>}
    {value.reference_watermark_closure ? <Watermarks closure={value.reference_watermark_closure} dag={dag} name="参照期" />
      : !preview && value.analysis_plan?.goal.comparing && <p className="tg-warn" role="alert">参照期缺少共同水位凭据。</p>}
  </section>
}

function Plan({ value: p, axes }: { value: TallyAnalysisPlanV3; axes?: TallyAxisDiscoveryResult }) {
  const names = new Map(axes?.common_axes.map(a => [a.term_id, a.label]))
  return <section className="tg-panel tg-stack" aria-label="分析计划">
    <h2>{goals[p.goal.goal]} · 分析计划</h2>
    <BudgetMeters items={[
      { label: '已检查节点', used: p.explored_nodes, limit: p.goal.max_plan_nodes, unit: '个' },
      { label: '预计成本', used: p.explored_cost, limit: p.goal.max_query_cost },
    ]} />
    {!p.complete && <div className="tg-warn" role="status"><strong>规划已截断，仍有未探索分支</strong>
      {p.unexplored_branches.map(b => <p key={b}>{b}</p>)}</div>}
    {p.selected_steps.length ? <Table title="已选择的方法" headers={['步骤', '分组', '复用观测', '成本']}>
      {p.selected_steps.map(step => <tr key={step.step_id}>
        <th scope="row">{step.operation} · {methods[step.method_id] ?? operations[step.operation]}</th>
        <td>{step.groups.map(g => names.get(g) || g).join('、') || '总体'}</td>
        <td>{step.reused_observations.map(o =>
          <div key={o.side} title={o.observation_id}>{o.side === 'target' ? '本期' : '参照期'} · {short(o.observation_id)}</div>)}
          {!step.reused_observations.length && '—'}</td><td>{step.estimated_cost}</td>
      </tr>)}
    </Table> : <p className="tg-warn">没有符合要求的步骤。</p>}
    {p.pruned_dominated.length > 0 && <p>已合并同一视角的高成本方案　{p.pruned_dominated.map(k => methods[k] || k).join('、')}</p>}
    {p.rejected_methods.length > 0 && <details className="tg-details"><summary>排除的方法与原因（{p.rejected_methods.length}）</summary>
      {p.rejected_methods.map(m => <p key={m.method_id}><b>{m.operation} · {methods[m.method_id] || m.method_id}</b>　{m.reason}</p>)}
    </details>}
    {axes && <>
      <h3>公共维度</h3>
      <div className="tg-line">{axes.common_axes.map(a => <span key={a.term_id} className="tg-pick">
        {a.label} · {a.origin === 'direct_fact' ? '直接绑定' : a.origin === 'static_relation' ? '静态关联' : '时态关联'}
      </span>)}{!axes.common_axes.length && '没有共同可用的维度'}</div>
      {axes.criterion && <p className="tg-meta">{axes.criterion}</p>}
      {axes.rejected_axes.length > 0 && <details className="tg-details"><summary>排除的维度与原因（{axes.rejected_axes.length}）</summary>
        {axes.rejected_axes.map(a => <p key={a.term_id}><b>{a.term_id}</b>　{a.reason}</p>)}
      </details>}
    </>}
  </section>
}

function Candidates({ value: v, axes }: { value: TallyMultiDimSearchResult; axes?: TallyAxisDiscoveryResult }) {
  const names = new Map(axes?.common_axes.map(a => [a.term_id, a.label]))
  const reserved = v.candidates.filter(c => c.reserved_for_cancellation).map(c => new Set(c.cells))
  const axis = (id: string) => names.get(id) || id
  return <section className="tg-panel tg-stack" aria-label="多维候选">
    <div className="tg-line"><h2>多维候选</h2>
      <span className="tg-meta">全局 {v.total_cells} 个联合格 · 已检查 {v.visited} 项 · 抵消保留 {v.marginal_cancellation_reserved} 项</span>
    </div>
    {!v.complete && <div className="tg-warn" role="status"><strong>仅在已检查范围内排名</strong>
      <p>未访问的维度组合　{v.unvisited_axes.map(group => group.map(axis).join(' × ')).join('、') || '部分组合内仍有未检查的成员'}</p>
    </div>}
    {v.scope_disclosure && <p>{v.scope_disclosure}</p>}
    <p className="tg-meta">各切片可能重叠，贡献不可直接相加。排名不代表因果关系。</p>
    <CancellationTornado search={v} axisLabels={names} />
    {v.candidates.length ? <Table title={v.complete ? '全局贡献排名' : '已检查范围内的贡献排名'} headers={['排名', '切片', '全局净贡献', '绝对贡献上界', '抵消比例']}>
      {v.candidates.map(c => {
        const child = reserved.some(cells => cells.size > c.cells.length && c.cells.every(i => cells.has(i)))
        return <tr key={c.candidate_id} className={c.reserved_for_cancellation ? 'tg-cancellation' : undefined}>
          <td>{c.rank}</td>
          <th scope="row">{Object.keys(c.predicate).map((k, i) => axis(k) + ' · ' + c.labels[i]).join(' / ')}
            {c.reserved_for_cancellation ? <div className="tg-pill caution">抵消保留</div> :
              child && <div className="tg-meta">对向切片</div>}</th>
          <td title={c.global_net}>{change(c.global_net, v.unit)}</td>
          <td title={c.abs_upper_bound}>{fmt(c.abs_upper_bound, v.unit, false, 4)}</td>
          <td>{fmt(c.cancellation_ratio, '%', false, 2, true)}</td>
        </tr>
      })}
    </Table> : <p>当前展示范围内没有满足条件的切片。</p>}
    {v.coverage && <p>切片并集净贡献　<b>{change(v.coverage.union, v.unit)}</b>　未覆盖　<b>{change(v.coverage.uncovered, v.unit)}</b></p>}
    {v.cutoff_ties > 0 && <p>另有 {v.cutoff_ties} 项与展示边界并列。</p>}
    {v.searched_axes.length > 0 && <details className="tg-details"><summary>已检查的维度组合</summary>
      <p>{v.searched_axes.map(group => group.map(axis).join(' × ')).join('、')}</p>
    </details>}
  </section>
}

export function DiscoveryEvidence({ value, preview = false }: { value: Evidence; preview?: boolean }) {
  return <>
    <ClaimLimits analysis={value.analysis} />
    {value.dag && <Dependencies value={value} dag={value.dag} preview={preview} />}
    {value.search && <Candidates value={value.search} axes={value.axis_discovery} />}
    {value.analysis_plan && <Plan value={value.analysis_plan} axes={value.axis_discovery} />}
  </>
}
