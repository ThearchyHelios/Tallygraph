import { useEffect, useMemo, useRef, useState } from 'react'
import { ArrowRight, Filter, ListChecks, X } from 'lucide-react'
import { actionKey, dayIn, offset, operations, pathLabel, refKinds, send, useJob,
  type Cap, type Logic, type Filter as FilterSpec, type Options, type Plan, type Query, type Release, type Result } from './api'
import { DateRangePresets, StatusPill } from './ui/primitives'
import { TemporalQuery } from './Temporal'
import { Definition, ErrorLine, Field, PlanView } from './common'

export const settings = (): Options => ({
  operations: [], groups: [], method: 'auto', players: 'direct',
  search: { depth: 2, support: 1, limit: 12, direction: 'both', max_candidates: 2000 },
})
export function exampleQuery(r: Release): Query {
  return { ...settings(), release_id: r.release_id, groups: ['line', 'shift'], operations: ['C06', 'C07', 'C08'],
    period: { start: '2026-12-22', end: '2026-12-23' }, filters: [],
    reference: { kind: 'actual', period: { start: '2026-12-15', end: '2026-12-16' } } }
}
function initial(r: Release): Query {
  if (r.object_id === 'factory_teep' && r.basis === '合成工厂班报 · 1.0') return exampleQuery(r)
  const start = r.calendar.closed_through ?? offset(dayIn(r.calendar.zone), -1)
  return { ...settings(), release_id: r.release_id, filters: [], reference: null,
    period: { start, end: offset(start, 1) } }
}

export function QueryForm({ releases, seed, onDone, onPlan }: {
  releases: Release[]; seed?: Query; onDone: (result: Result) => void; onPlan?: (query: Query) => void
}) {
  const [query, set] = useState(() => seed ?? initial(releases[0]))
  const release = releases.find(r => r.release_id === query.release_id) ?? releases[0]
  const [plan, setPlan] = useState<Plan>()
  const preview = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (plan) {
      preview.current?.focus({ preventScroll: true })
      preview.current?.scrollIntoView?.({ block: 'start' })
    }
  }, [plan])
  const [key, setKey] = useState('')
  const [partial, allow] = useState(false)
  const [reviewed, setReviewed] = useState(false)
  const job = useJob()
  const ref = query.reference
  const refChoice = ref?.kind === 'actual' ? (ref.previous ? 'previous' : 'actual') : ref?.approved_id ? 'id-' + ref.approved_id : 'none'
  const resetPlan = () => {
    setPlan(undefined)
    setKey('')
    allow(false)
    setReviewed(false)
    job.clear()
  }
  const setQuery = (update: Partial<Query>) => {
    resetPlan()
    set({ ...query, ...update, ...(release.learned ? { question: '' } : {}) })
  }
  const active = !release.paused && release.active && !release.needs_types
  const describe = (node: Logic): string => {
    if (typeof node === 'number') {
      const f = query.filters[node]
      return release.dimensions[f.dimension].label + (f.op === 'in' ? ' 属于 ' : ' 排除 ') + f.members.map(x => '「' + x + '」').join('、')
    }
    if ('not' in node) return '非（' + describe(node.not) + '）'
    return '（' + ('all' in node ? node.all.map(describe).join(' 且 ') : node.any.map(describe).join(' 或 ')) + '）'
  }
  const caps = useMemo(() => {
    const list: Cap[] = []
    if (release.additive) list.push('C05')
    if (release.ratio) list.push('C06')
    if (release.formula) list.push('C07')
    if ((release.ratio || release.additive) && Object.keys(release.dimensions).length > 1) list.push('C08')
    return list.filter(k => release.operations.includes(k))
  }, [release])
  const updateFilter = (i: number, value: Partial<FilterSpec>) =>
    setQuery({ filters: query.filters.map((f, j) => i === j ? { ...f, ...value } : f) })
  function selectReference(value: string) {
    const independent = query.operations.filter(c => ['C01', 'C02', 'C03'].includes(c))
    if (value === 'none') setQuery({ reference: null, operations: independent })
    else if (value === 'previous') setQuery({ reference: { kind: 'actual', previous: true } })
    else if (value === 'actual') setQuery({ reference: { kind: 'actual',
      period: { start: offset(query.period.start, -7), end: offset(query.period.end, -7) } } })
    else {
      const id = value.slice(3)
      const approved = release.references[id]
      setQuery({ reference: { kind: approved.kind, approved_id: id }, operations: independent })
    }
  }
  const submit = () => job.run(async () => {
    if (!plan) {
      setPlan(await send<Plan>('/plan', query))
      setKey(actionKey())
      onPlan?.(query)
    } else {
      const result = await send<Result>('/execute', { request: query, plan_id: plan.plan_id, key, allow_partial: partial })
      onDone(result)
    }
  })
  const selector = <Field label="已发布指标">
    <select name="release" className="field" value={release.release_id} onChange={e => {
      const r = releases.find(item => item.release_id === e.target.value)
      if (r) { resetPlan(); set(initial(r)) }
    }}>{releases.map(r => <option key={r.release_id} value={r.release_id}>{r.name} · {r.binding_key} v{r.version}</option>)}</select>
  </Field>
  if (release.supports_as_of != null) return <TemporalQuery key={release.release_id} release={release} initial={query.period}>
    {selector}
  </TemporalQuery>

  const rows = query.row_budget ?? 50000
  const queries = query.query_budget ?? 8
  const disabled = !active || job.busy || plan?.status === 'blocked' ||
    plan?.status === 'partial' && !partial || Boolean(plan && query.question && !reviewed)
  return <form className="tg-columns tg-workbench" method="post" action="/api/tally/plan" aria-label="选择查询条件"
    onSubmit={e => { e.preventDefault(); if (!disabled) void submit() }}>
    <div className="tg-panel tg-form tg-workform">
      <fieldset disabled={job.busy} className="tg-stack">
        <legend className="sr-only">查询条件</legend>
        <fieldset className="tg-query-section">
          <legend><span aria-hidden>1</span>指标与时间窗口</legend>
          {selector}
          <div className="tg-dates">
            <Field label="本期开始"><input type="date" className="field" required name="from" value={query.period.start}
              onChange={e => setQuery({ period: { start: e.target.value, end: offset(e.target.value, 1) } })} /></Field>
            <Field label="本期结束（含）"><input type="date" className="field" required min={query.period.start}
              name="through" value={offset(query.period.end, -1)}
              onChange={e => setQuery({ period: { ...query.period, end: offset(e.target.value, 1) } })} /></Field>
          </div>
          <DateRangePresets anchorEnd={query.period.end} onSelect={period => setQuery({ period })} />
        </fieldset>
        <fieldset className="tg-query-section">
          <legend><span aria-hidden>2</span>比较参照</legend>
          <select name="reference" aria-label="比较参照" value={refChoice} className="field" onChange={e => selectReference(e.target.value)}>
            <option value="none">仅查本期</option><option value="previous">前一等长期间</option><option value="actual">指定实际期间</option>
            {Object.entries(release.references).map(([k, v]) => <option key={k} value={'id-' + k}>
              {refKinds[v.kind]} · {v.label}（{v.period.start}）</option>)}
          </select>
          {ref?.period && <div className="tg-dates">
            <Field label="参照开始"><input type="date" className="field" required name="baseFrom" value={ref.period.start}
              onChange={e => setQuery({ reference: { kind: 'actual', period: { start: e.target.value, end: offset(e.target.value, 1) } } })} /></Field>
            <Field label="参照结束（含）"><input type="date" className="field" name="baseThrough" min={ref.period.start}
              required value={offset(ref.period.end, -1)} onChange={e => setQuery({ reference: { kind: 'actual',
                period: { ...ref.period!, end: offset(e.target.value, 1) } } })} /></Field>
          </div>}
        </fieldset>
        <fieldset className="tg-query-section">
          <legend><span aria-hidden>3</span>分组与筛选</legend>
          {Object.keys(release.dimensions).length ? <>
            <fieldset className="tg-toggles">
              <legend>分组维度</legend>
              {Object.entries(release.dimensions).map(([k, d]) => <label key={k}>
                <input name="group" type="checkbox" value={k} checked={query.groups.includes(k)}
                  onChange={e => {
                    const groups = e.target.checked ? [...query.groups, k] : query.groups.filter(g => g !== k)
                    setQuery({ groups, operations: groups.length ? query.operations : query.operations.filter(c => c !== 'C03') })
                  }} />
                {d.label}
              </label>)}
            </fieldset>
            {query.groups.length > 0 && release.operations.includes('C03') && !release.scalar &&
              <label className="tg-pick">
                <input name="rollup" type="checkbox" checked={query.operations.includes('C03')}
                  onChange={e => setQuery({ operations: e.target.checked ? [...query.operations, 'C03'] :
                    query.operations.filter(c => c !== 'C03') })} />
                合并分组状态，核对总体
              </label>}
            <div className="tg-tight">
              {query.logic != null ? <>
                <p>沿用已确认的条件　{describe(query.logic)}</p>
                <button className="tg-link" type="button" onClick={() => setQuery({ logic: null, filters: [] })}>清除整组筛选</button>
              </> : <>
                {query.filters.length > 1 && <p>以下各行同时满足，行内任一成员匹配即命中。</p>}
                {query.filters.map((f, i) => <div key={i} className="tg-filter">
                  <select className="field" name="filter" aria-label="筛选维度" value={f.dimension} onChange={e => updateFilter(i, { dimension: e.target.value })}>
                    {Object.entries(release.dimensions).map(([k, d]) => <option key={k} value={k}>{d.label}</option>)}
                  </select>
                  <select className="field" aria-label="纳入或排除" name="condition" value={f.op}
                    onChange={e => updateFilter(i, { op: e.target.value as FilterSpec['op'] })}><option value="in">纳入</option><option value="exclude">排除</option></select>
                  <button type="button" className="btn btn-xs btn-ghost" aria-label="删除条件" onClick={() => setQuery({ filters: query.filters.filter((_, j) => i !== j) })}><X size={14} /></button>
                  <input aria-label="成员标识，多个用逗号分隔" name="members" className="field" placeholder="成员标识，多个用逗号分隔" required
                    value={f.members.join(',')} onChange={e => updateFilter(i, { members: e.target.value.split(/[,，]/) })} />
                </div>)}
                <button className="tg-link" type="button" onClick={() => setQuery({ filters: [...query.filters,
                  { dimension: Object.keys(release.dimensions)[0], members: [], op: 'in' }] })}><Filter size={13} aria-hidden />添加筛选</button></>}
            </div>
          </> : <p className="tg-meta">此指标仅提供总值，没有可选维度。</p>}
        </fieldset>
        <fieldset className="tg-query-section">
          <legend><span aria-hidden>4</span>归因视角</legend>
          {!caps.length ? <p className="tg-meta">此版本没有可用的归因视角。</p> :
            ref?.kind !== 'actual' ? <p className="tg-meta">选择前一等长期间或指定实际期间后，可按视角拆解变化。</p> :
            <div className="tg-toggles">
              {caps.map(c => <label key={c}><input name="operation" type="checkbox" value={c} checked={query.operations.includes(c)}
                onChange={e => setQuery({ operations: e.target.checked ? [...query.operations, c] : query.operations.filter(op => op !== c) })} />{operations[c]}</label>)}
            </div>}
        </fieldset>
        <details className="tg-details tg-advanced">
          <summary>方法与执行限制 <StatusPill>{rows.toLocaleString('zh-CN')} 行 · {queries} 次查询</StatusPill></summary>
          <div className="tg-stack">
            <Field label="指定实现">
              <select name="implementation" className="field" value={query.implementation ?? ''} onChange={e => setQuery({ implementation: e.target.value || null })}>
                <option value="">按材料和查询成本选择</option>
                {release.paths.map(x => <option key={x.key} value={x.key}>{pathLabel(x.kind)} · {x.key}</option>)}
              </select>
            </Field>
            {query.operations.includes('C07') && <>
              <Field label="替换对象"><select name="players" className="field" value={query.players}
                onChange={e => setQuery({ players: e.target.value as Options['players'] })}>
                <option value="direct">直接因子</option><option value="underlying">底层基础量</option>
              </select></Field>
              <Field label="分配方法"><select name="method" className="field" value={query.method}
                onChange={e => setQuery({ method: e.target.value as Options['method'] })}>
                <option value="auto">自动选择精确法</option><option value="shapley">精确 Shapley</option>
                <option value="integral">乘积积分法</option><option value="lmdi">对数平均法</option>
              </select></Field>
            </>}
            {query.operations.includes('C08') && <>
              <div className="tg-dates">
                <Field label="组合阶数"><input className="field" type="number" name="depth" min="1" max="5" value={query.search.depth}
                  onChange={e => setQuery({ search: { ...query.search, depth: Number(e.target.value) } })} /></Field>
                <Field label="最小支持量"><input className="field" type="number" name="support" min="1" value={query.search.support}
                  onChange={e => setQuery({ search: { ...query.search, support: Number(e.target.value) } })} /></Field>
              </div>
              <Field label="排查方向"><select name="direction" className="field" value={query.search.direction}
                onChange={e => setQuery({ search: { ...query.search, direction: e.target.value as Options['search']['direction'] } })}>
                <option value="both">双向</option><option value="up">正向</option><option value="down">负向</option>
              </select></Field>
            </>}
            <div className="tg-dates">
              <Field label="最多读取行数"><input name="rows" className="field" type="number" min="1" max="250000" value={rows}
                onChange={e => setQuery({ row_budget: Number(e.target.value) })} /></Field>
              <Field label="最多查询次数"><input name="queries" className="field" type="number" min="1" max="40" value={queries}
                onChange={e => setQuery({ query_budget: Number(e.target.value) })} /></Field>
            </div>
            <Field label="知识截止时点（带时区，可留空）"><input name="asOf" className="field" value={query.as_of ?? ''} placeholder="2026-12-22T10:00:00+08:00"
              onChange={e => setQuery({ as_of: e.target.value || null })} /></Field>
          </div>
        </details>
        {!active && <p className="tg-warn">{release.needs_types ? '旧学习定义缺少字段类型。可在建模与发布中从原定义修订、试算并复审。' : '当前发布已暂停或被其他版本替代。'}</p>}
        {!plan && <ErrorLine message={job.error} />}
        <div className="tg-preview-action">
          {plan ? <button type="button" className="btn" onClick={resetPlan}>
            取消计划，重新预览
          </button> : <button type="submit" className="btn btn-primary" disabled={disabled}>
            <ListChecks size={15} aria-hidden />{job.busy ? '正在处理…' : '预览计划'}
          </button>}
        </div>
      </fieldset>
    </div>
    <div className="tg-stack">
      {plan && <div className="tg-stack tg-preview" ref={preview} tabIndex={-1} role="group" aria-label="核对并执行查询">
        <PlanView plan={plan} />
        <fieldset disabled={job.busy} className="tg-action-bar">
          {plan.status === 'partial' && <label className="tg-pick tg-warn"><input name="partial" type="checkbox" checked={partial}
            onChange={e => allow(e.target.checked)} /> 接受仅交付当前可用的结果</label>}
          {query.question && <label className="tg-pick">
            <input type="checkbox" required name="confirmed" checked={reviewed} onChange={e => setReviewed(e.target.checked)} />
            已核对原问题中的范围、筛选、期间和参照，以当前计划为准
          </label>}
          <ErrorLine message={job.error} />
          <button type="submit" className="btn btn-primary" disabled={disabled}>
            <ArrowRight size={15} aria-hidden />{job.busy ? '正在处理…' : '执行查询'}
          </button>
        </fieldset>
      </div>}
      <Definition release={release} />
    </div>
  </form>
}
