import { useState } from 'react'
import { ArrowRight, ChartNoAxesCombined, GitBranch, Table2 } from 'lucide-react'
import { read, short, useJob, type Data } from './api'
import { ErrorLine, Field } from './common'
import { SectionCard, StatusPill } from './ui/primitives'

export type Sources = { metrics: Data[]; sources: Data[]; workflows: Data[] }
type Load = (item: Data, notes?: string[]) => void

export function TableBuilder({ sources, load }: { sources: Data[]; load: Load }) {
  const [sid, source] = useState('')
  const [table, select] = useState('')
  const [method, change] = useState('sum')
  const [dims, choose] = useState<string[]>([])
  const db = sources.find(x => x.id === sid)
  const fields: Data[] = db?.tables[table] || []
  const column = (label: string, name: string, optional = false) => <Field label={label}>
    <select name={name} className="field" required={!optional}>
      <option value="">{optional ? '无' : '选择字段'}</option>
      {fields.map(x => <option value={x.name} key={x.name}>{x.name} · {x.type}</option>)}
    </select>
  </Field>
  function build(form: FormData) {
    const val = (k: string) => String(form.get(k) ?? '').trim()
    const ratio = method === 'ratio', average = method === 'mean'
    const key = val('business_key'), version = val('version')
    const roles: Data = {}, dimensions: Data = {}, measures: Data = {}, formulas: Data = {}, columns: Data = {}
    for (const name of dims) {
      const i = fields.findIndex(x => x.name === name)
      const id = /^[a-zA-Z][a-zA-Z0-9_]{0,50}$/.test(name) ? name : 'dim_' + i
      roles[id] = { column: name }
      dimensions[id] = { label: name, entity: id, role: id }
    }
    const unit = ratio ? '%' : val('unit')
    measures.a = { label: val('amount') || '计入条数', fact: 'records', unit: ratio ? '' : unit,
      state: ratio || average ? 'sum' : method }
    if (method !== 'count') columns.a = val('amount')
    if (ratio || average) {
      measures.b = { label: average ? '计入条数' : val('exposure'), fact: 'records',
        state: average ? 'count' : 'sum', domain: 'nonnegative' }
      if (ratio) columns.b = val('exposure')
      formulas.result = { label: val('name'), op: 'divide', inputs: ['a', 'b'] }
    }
    const fact: Data = { source_id: sid, table, fields: columns, roles, key: key ? [key] : [], date_column: val('clock'),
      date_kind: val('clock_type'), revision: version || null, cancelled: val('cancelled') || null }
    const model = { name: val('name'), object_id: val('key'), basis: val('basis'), owner: val('owner'),
      population: val('population'), unit, format: ratio ? 'percent' : 'number', output: ratio || average ? 'result' : 'a',
      dimensions, facts: { records: { label: val('name'), grain: key || '有效来源行',
        revision: version ? 'latest' : key ? 'unique' : 'rows',
        missing_group: form.has('absence') ? 'structural_zero' : 'unknown' } }, measures, formulas,
      policy: { compare: ratio ? 'percentage_points' : 'difference', allow_binary_float: form.has('float') } }
    const binding = { basis: db!.name + ' · ' + table, calendar: { zone: val('zone'), cutoff: val('cutoff') },
      implementations: [{ kind: 'tables', facts: { records: fact } }] }
    load({ model, binding }, ['请确认业务日期、计入键和分母口径。需要多事实、成员映射或调查证据时可继续编辑定义。'])
  }
  return <form className="tg-stack" aria-label="从表建模" method="post" action="/api/tally/impact"
    onSubmit={e => { e.preventDefault(); build(new FormData(e.currentTarget)) }}>
    <SectionCard title="从受管数据表建模" icon={<Table2 size={18} aria-hidden />}
      badge={<StatusPill tone="accent">{fields.length ? fields.length + ' 个字段' : sources.length + ' 个只读数据源'}</StatusPill>}>
      <div className="tg-dates">
        <Field label="只读数据源"><select name="source" className="field" value={sid} required
          onChange={e => { source(e.target.value); select(''); choose([]) }}>
          <option value="">选择来源</option>{sources.map(x => <option key={x.id} value={x.id}>{x.name}</option>)}
        </select></Field>
        <Field label="物理表"><select name="table" className="field" value={table} required disabled={!db}
          onChange={e => { select(e.target.value); choose([]) }}>
          <option value="">选择已同步结构的表</option>
          {Object.keys(db?.tables ?? {}).map(t => <option key={t}>{t}</option>)}
        </select></Field>
      </div>
      {db && !Object.keys(db.tables).length && <p role="status">此来源尚未同步表结构。</p>}
    </SectionCard>
    {fields.length > 0 && <div className="tg-stack" key={sid + '/' + table}>
      <section className="tg-section-card">
        <h3>指标与计算方式</h3>
        <div className="tg-dates">
          <Field label="指标名称"><input className="field" name="name" required /></Field>
          <Field label="稳定标识（字母开头）"><input className="field" name="key" required maxLength={96}
            pattern="[a-zA-Z][a-zA-Z0-9_]*" placeholder="daily_sales" /></Field>
          <Field label="度量方式"><select name="method" className="field" value={method} onChange={e => change(e.target.value)}>
            <option value="sum">求和</option><option value="count">计数</option><option value="distinct">主体去重</option>
            <option value="ratio">分子和 ÷ 分母和</option><option value="mean">算术平均</option>
            <option value="min">最小值</option><option value="max">最大值</option><option value="latest">期末状态</option>
          </select></Field>
          <Field label="单位"><input name="unit" className="field" key={method} defaultValue={method === 'ratio' ? '%' : ''} readOnly={method === 'ratio'} /></Field>
          {method !== 'count' && column(method === 'ratio' ? '分子' : '取值列', 'amount')}
          {method === 'ratio' && column('分母', 'exposure')}
        </div>
        <h3>业务日期与计入规则</h3>
        <div className="tg-dates">
          {column('业务日期或时刻', 'clock')}
          <Field label="日期语义"><select name="clock_type" className="field">
            <option value="business_date">已归属的业务日期</option><option value="local_time">业务时区发生时间</option>
            <option value="instant">含偏移的实际时刻</option>
          </select></Field>
          <Field label="业务时区"><input name="zone" required className="field" defaultValue="Asia/Shanghai" /></Field>
          <Field label="切日时刻"><input type="time" required className="field" name="cutoff" defaultValue="00:00" /></Field>
          {column('唯一计入键（可选）', 'business_key', true)}
          {column('修订顺序列（需计入键）', 'version', true)}
          {column('撤销标记（需修订列）', 'cancelled', true)}
        </div>
        <fieldset className="tg-toggles">
          <legend>可用维度 · 已选 {dims.length} 项</legend>
          {fields.map(col => <label key={col.name}><input type="checkbox" name="dimensions" value={col.name}
            checked={dims.includes(col.name)} onChange={e => choose(e.target.checked ? [...dims, col.name] : dims.filter(d => d !== col.name))} />
            {col.name}</label>)}
        </fieldset>
      </section>
      <section className="tg-section-card">
        <h3>业务范围与依据</h3>
        <div className="tg-dates">
          <Field label="业务负责人"><input name="owner" required className="field" /></Field>
          <Field label="口径依据"><input name="basis" required className="field" /></Field>
        </div>
        <Field label="计入总体"><input name="population" className="field" required placeholder="例如，已完成结算的订单" /></Field>
        <label className="tg-pick"><input type="checkbox" name="float" />允许按驱动返回的浮点数十进制表示计算</label>
        <label className="tg-pick"><input type="checkbox" name="absence" />已确认缺席成员代表真实零暴露</label>
        <div><button className="btn btn-primary" type="submit">生成待审定义 <ArrowRight size={14} aria-hidden /></button></div>
      </section>
    </div>}
  </form>
}

export function FromAsset({ sources, load }: { sources: Sources; load: Load }) {
  const job = useJob()
  const [workflow, setWorkflow] = useState('')
  const wf = sources.workflows[Number(workflow)]
  const fields = workflow ? Object.keys(wf?.entry_schema?.properties ?? {}) : []
  function create(form: FormData) {
    const id = form.get('metric')
    const target = wf.metrics.find((m: Data) => m.id === id)
    const path = { kind: 'workflow', workflow_id: wf.workflow_id, version: wf.version, card_id: wf.card.node_id,
      publication_id: wf.publication.id, manifest: wf.publication.manifest, metric_id: id, start_input: form.get('from'),
      end_input: form.get('until') || null, end_inclusive: form.has('inclusive'), divisor: Number(form.get('divisor')),
      equivalence: form.get('basis') }
    load({ model: { object_id: form.get('key'), name: target.name || target.id, basis: wf.workflow_name, owner: form.get('owner'),
      output: 'scalar', unit: target.unit || '', format: target.unit === '%' ? 'percent' : 'number',
      policy: { compare: target.unit === '%' ? 'percentage_points' : 'difference' }, population: form.get('population') },
      binding: { basis: form.get('basis'), implementations: [path], uses: ['explore'] } },
    ['固定标量仅开放读数和比较。请核对日期参数、固定业务范围及输出精度。'])
  }
  return <div className="tg-stack">
    <SectionCard title="独立语义指标" icon={<ChartNoAxesCombined size={18} aria-hidden />}
      subtitle="提取已启用指标的定义与绑定，核对后提交审核。"
      badge={<StatusPill tone="accent">{sources.metrics.length} 个可用指标</StatusPill>}>
      <form method="get" action="/api/tally/sources" aria-label="导入独立指标" className="tg-line" onSubmit={e => {
        e.preventDefault()
        const id = new FormData(e.currentTarget).get('metric')
        void job.run(async () => { const item = await read<Data>('/import/metrics/' + id); load(item.definition, item.notes) })
      }}>
        <select className="field" name="metric" aria-label="独立指标" required><option value="">选择已启用的独立指标</option>
          {sources.metrics.map(m => <option key={m.id} value={m.id}>{m.name} · {m.key}</option>)}
        </select>
        <button type="submit" className="btn btn-primary" disabled={job.busy || !sources.metrics.length}>提取草案</button>
      </form>
      <ErrorLine message={job.error} />
    </SectionCard>
    <SectionCard title="已发布的工作流口径" icon={<GitBranch size={18} aria-hidden />}
      subtitle="绑定固定版本的输出，确认业务日期与数值换算。"
      badge={<StatusPill>{sources.workflows.length} 个工作流口径</StatusPill>}>
      <form aria-label="工作流口径建模" className="tg-stack" method="post" action="/api/tally/impact"
        onSubmit={e => { e.preventDefault(); create(new FormData(e.currentTarget)) }}>
        <select className="field" name="publication" value={workflow} onChange={e => setWorkflow(e.target.value)} aria-label="工作流口径" required>
          <option value="">选择有发布清单的工作流口径</option>{sources.workflows.map((w, i) =>
            <option key={i} value={i}>{w.workflow_name} v{w.version} · {w.card.title}</option>)}
        </select>
        {workflow && wf && <div className="tg-stack" key={workflow}>
          <div className="tg-gov-facts"><StatusPill tone="accent">固定标量</StatusPill>
            <span>发布事件 <code>{short(wf.publication.id)}</code></span><span>清单 <code>{short(wf.publication.manifest)}</code></span>
          </div>
          <div className="tg-dates">
            <Field label="固定输出"><select name="metric" className="field" required>
              {wf.metrics.map((m: Data) => <option key={m.id} value={m.id}>{m.name || m.id}</option>)}
            </select></Field>
            <Field label="业务标识"><input name="key" pattern="[a-zA-Z][a-zA-Z0-9_]*" className="field" required /></Field>
            <Field label="业务日期参数"><select name="from" className="field" required>{fields.map(x => <option key={x}>{x}</option>)}</select></Field>
            <Field label="结束日期参数"><select name="until" className="field"><option value="">仅单日</option>
              {fields.map(x => <option key={x}>{x}</option>)}</select></Field>
            <Field label="数值口径"><select className="field" name="divisor">
              <option value="1">保留原值</option><option value="100">百分制转为比率</option>
            </select></Field>
            <Field label="负责人"><input name="owner" className="field" required /></Field>
          </div>
          <label className="tg-pick"><input name="inclusive" type="checkbox" />结束日期包含当日</label>
          <Field label="业务总体"><input name="population" className="field" required /></Field>
          <Field label="输出与原生口径的对应依据"><input name="basis" className="field" required /></Field>
          <div><button type="submit" className="btn btn-primary">生成标量定义</button></div>
        </div>}
      </form>
    </SectionCard>
  </div>
}
