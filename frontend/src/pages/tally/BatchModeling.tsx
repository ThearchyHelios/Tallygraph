import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertTriangle, Database, FileUp, GitBranch, Inbox, Layers, Link2, ListChecks, Network, Play, Plus,
  RefreshCw, SearchX, Table2,
} from 'lucide-react'
import { patch, read, send, useJob, useRemote, type Catalog, type Data, type Release } from './api'
import { ErrorLine, Field, maskRestrictedPath, screenDisclosure } from './common'
import { ModelChoice } from './Learn'
import { EmptyState, FilterBar, KpiCard, KpiStrip, LifecycleStepper, SectionCard, StatusPill, type PillTone } from './ui/primitives'

const base = '/v2/batch-modeling'
const batches = base + '/batches'
const batchPath = (id: string) => batches + '/' + encodeURIComponent(id)
const tableLimit = 12
const waveLimit = 20
const specLimit = 200000

type Source = {
  id: string; name: string; kind: string; table_count: number; tables: { table: string; label: string }[]
}
type Directory = { sources: Source[]; total_sources: number; total_tables: number; published_metrics_count: number }
type TableRef = { source_id: string; table: string }
type Candidate = TableRef & {
  source_name: string; label: string; score: number; reasons: string[]; matched_columns: string[]
}
type Metric = {
  id: string; metric_key: string; name: string; kind: 'leaf' | 'composite'; layer: number; unit: string
  depends_on: string[]; external_release_ids: string[]; recommended_sources: Candidate[]; selected_sources: TableRef[]
  status: string; can_edit?: boolean; can_launch: boolean; blocked_reason: string | null; study_id: string | null; draft_id: string | null
  release_id: string | null; last_error: string | null; diagnostics?: { cross_db_sources?: string[] }
}
type Entry = Pick<Metric, 'metric_key' | 'name' | 'layer' | 'status' | 'study_id' | 'draft_id'> & {
  item_id: string; summary: string
}
type BatchInfo = { id: string; name: string; zone: string }
type Batch = BatchInfo & {
  plan_digest?: string
  summary: {
    total: number; leaf: number; composite: number; layers: number; distinct_databases: number
    ready_to_launch: number; in_progress: number; needs_action: number; published: number; failed: number
  }
  conformed_dimensions: { key: string; label: string; conflict: unknown }[]
  warnings: { code: string; metric_key?: string; message: string }[]
  items: Metric[]; inbox: Record<string, Entry[]>
}
type Outcome = { item_id: string; metric_key: string; outcome: 'launched' | 'failed'; study_id: string | null; error: string | null }
type Review = (id: string) => void
type Run = (target: string, action: () => Promise<void>) => void

const steps = [
  { label: '粘贴指标与选库', detail: '跨库全量可见' },
  { label: '核对分层 DAG 与推荐表', detail: '每原子指标 ≤ 12 张表' },
  { label: '按层并发启动学习', detail: '先原子层、后复合层' },
  { label: '集中审签与发布解锁', detail: '统一待办收件箱' },
]
const groups = [
  { title: '待澄清问题', keys: ['needs_clarification'], action: '前往澄清' },
  { title: '待审核包登记', keys: ['needs_registration'], action: '去登记审核包' },
  { title: '待实库试算', keys: ['needs_trial'], action: '去试算' },
  { title: '待送审发布', keys: ['ready_to_submit', 'draft_pending_review'], action: '打开学习任务' },
  { title: '已解锁下一层', keys: ['ready_to_launch_next_wave'], action: '前往启动', launch: true },
  { title: '启动失败需重试', keys: ['failed'], action: '前往重试' },
]
const states: Record<string, [string, PillTone]> = {
  planned: ['待就绪', 'neutral'], ready: ['可启动', 'good'], launching: ['启动中', 'accent'],
  studying: ['学习中', 'accent'], needs_clarification: ['待澄清', 'caution'], needs_registration: ['待登记', 'caution'],
  needs_trial: ['待试算', 'caution'], ready_to_submit: ['待送审', 'caution'], draft_pending_review: ['待审核', 'caution'],
  published: ['已发布', 'good'], failed: ['失败', 'danger'], skipped: ['已跳过', 'neutral'],
}
const pending = new Set(['needs_clarification', 'needs_registration', 'needs_trial', 'ready_to_submit', 'draft_pending_review'])
const filters = [
  { id: 'all', label: '全部' }, { id: 'leaf', label: 'Layer 0 原子' }, { id: 'composite', label: 'Layer 1+ 复合' },
  { id: 'ready', label: '可启动' }, { id: 'action', label: '待处理' }, { id: 'published', label: '已发布' },
  { id: 'failed', label: '失败' },
]
const warningLabels: Record<string, string> = {
  cross_db_multi_fact: '跨库多事实表', fan_in_exceeds_32: '上游依赖超过 32 项',
  dimension_conflict: '维度冲突', no_candidate_tables: '未找到候选表',
}

// Only display public fields. A reason, error or matched column can itself contain a restricted path.
const restricted = (value: string) => /private_|source_pins|payload|full_partitions/i.test(value)
function display(value?: string | null) {
  if (typeof value !== 'string') return ''
  const path = maskRestrictedPath(value)
  return restricted(path) ? '已隐藏受限信息' : path
}
const approved = (choice: Data, providers: Data[]) => choice.approved === true &&
  providers.some(p => p.id === choice.provider && p.destination === choice.destination)
const tableKey = (row: TableRef) => JSON.stringify([row.source_id, row.table])
const sameTable = (a: TableRef, b: TableRef) => a.source_id === b.source_id && a.table === b.table
const canEdit = (item: Metric) =>
  item.can_edit !== undefined
    ? item.can_edit === true
    : ['planned', 'ready', 'failed', 'skipped'].includes(item.status) && !item.study_id && !item.release_id
function StudyLink({ id, label = '打开学习任务' }: { id: string; label?: string }) {
  return restricted(id) ? null : <Link className="btn btn-sm" to={'/tally/models?study=' + encodeURIComponent(id)}>{label}</Link>
}

const example = [
  { metric_key: 'erp_revenue', name: 'ERP 净销售额', kind: 'leaf', unit: '元', dimensions: ['product'],
    materials: '按业务日期和产品汇总已完成订单的销售金额，扣除当日退货。' },
  { metric_key: 'mes_output', name: 'MES 合格产量', kind: 'leaf', unit: '件', dimensions: ['product'],
    materials: '按完工日期和产品汇总生产工单的合格入库数量，剔除返工件。' },
  { metric_key: 'finance_cost', name: '财务销售成本', kind: 'leaf', unit: '元', dimensions: ['product'],
    materials: '按记账日期和产品汇总财务已过账的主营业务成本，冲销按负数计入。' },
  { metric_key: 'gross_profit', name: '产品毛利', kind: 'composite', unit: '元', dimensions: ['product'],
    materials: '同期同一产品的 ERP 净销售额减去财务销售成本。', depends_on: ['erp_revenue', 'finance_cost'] },
  { metric_key: 'profit_per_unit', name: '每件合格品毛利', kind: 'composite', unit: '元/件', dimensions: ['product'],
    materials: '用产品毛利除以同期 MES 合格产量，产量为零时不计算。', depends_on: ['gross_profit', 'mes_output'] },
]

function CreatePlan({ directory, providers, create, error }: {
  directory?: Directory; providers: Data[]; create: (body: Data) => void; error: string
}) {
  const [name, setName] = useState('')
  const [zone, setZone] = useState(() => Intl.DateTimeFormat().resolvedOptions().timeZone)
  const [topK, setTopK] = useState('6')
  const [spec, setSpec] = useState('')
  const [ids, setIds] = useState<string[]>([])
  const [ai, setAi] = useState(false)
  const [consent, setConsent] = useState<Data>({})
  const fileInput = useRef<HTMLInputElement>(null)
  const fileJob = useJob()
  const revoke = () => setConsent(prev => ({ ...prev, approved: false }))
  const loadFile = (file: File) => fileJob.run(async () => {
    if (!/\.(csv|md|txt)$/i.test(file.name)) throw new Error('请选择 .csv、.md 或 .txt 文件。')
    const limitMessage = '指标说明最多 200,000 字，请缩短文件后重新导入。'
    if (file.size > specLimit * 4) throw new Error(limitMessage)
    const contents = await file.text()
    if (contents.length > specLimit) throw new Error(limitMessage)
    setSpec(contents)
    revoke()
  })
  const valid = name.trim() && zone.trim() && spec.trim() && Number.isInteger(+topK) && +topK >= 1 && +topK <= 12 &&
    !fileJob.busy && (!ai || approved(consent, providers))
  return <form className="tg-stack" aria-label="创建批量计划" onSubmit={e => {
    e.preventDefault()
    if (valid) create({ name: name.trim(), zone: zone.trim(), raw_spec: spec, items: null, source_ids: ids,
      top_k: +topK, use_model: ai, consent: ai ? consent : null })
  }}>
    <SectionCard title="跨库目录" icon={<Database size={18} aria-hidden />}
      subtitle="按目录检索候选表，规划阶段不读取业务行。选库数量不限。">
      {directory && <>
        <div className="tg-gov-heading">
          <strong>已接入 {directory.total_sources} 个数据库 · 共 {directory.total_tables} 张表 · 已发布 {directory.published_metrics_count} 个指标</strong>
          {!!ids.length && <StatusPill tone="accent">已选 {ids.length} 个库</StatusPill>}
        </div>
        <div className="tg-gov-chips" role="group" aria-label="选择只读数据库">
          <button type="button" className="tg-chip" aria-pressed={!ids.length} onClick={() => { setIds([]); revoke() }}>全部已授权只读库</button>
          {directory.sources.map(db => <button key={db.id} type="button" className="tg-chip tg-batch-db"
            aria-pressed={ids.includes(db.id)} onClick={() => {
              setIds(ids.includes(db.id) ? ids.filter(id => id !== db.id) : [...ids, db.id])
              revoke()
            }}>
            {display(db.name)} <span>{display(db.kind)}</span> {db.table_count} 张表
          </button>)}
        </div>
        {!directory.sources.length && <p>暂无可用只读库。请先到<Link className="tg-link" to="/data">数据目录</Link>接入表格或同步结构。</p>}
      </>}
    </SectionCard>
    <SectionCard title="指标清单" icon={<ListChecks size={18} aria-hidden />}
      actions={<>
        <input hidden ref={fileInput} type="file" accept=".csv,.md,.txt" aria-label="指标文件"
          onChange={e => {
            const file = e.target.files?.[0]
            e.target.value = ''
            if (file) void loadFile(file)
          }} />
        <button type="button" className="btn btn-sm" disabled={fileJob.busy} onClick={() => fileInput.current?.click()}>
          <FileUp size={14} aria-hidden />导入 .csv / .md / .txt 文件
        </button>
        <button type="button" className="btn btn-sm" disabled={fileJob.busy} onClick={() => {
          setName(name || 'ERP、MES 与财务跨库经营指标')
          setSpec('[\n' + example.map(row => JSON.stringify(row)).join(',\n') + '\n]')
          fileJob.clear()
          revoke()
        }}>加载跨库示例</button>
      </>}>
      <div className="tg-batch-fields" onChange={revoke}>
        <Field label="计划名称"><input name="name" className="field" required maxLength={180} value={name}
          placeholder="例如 产品盈利能力分析" onChange={e => setName(e.target.value)} /></Field>
        <Field label="业务时区（IANA）"><input name="zone" className="field" required maxLength={80} value={zone}
          onChange={e => setZone(e.target.value)} /></Field>
        <Field label="每项推荐表数（1–12）"><input name="top_k" type="number" className="field" min={1} max={12} required
          value={topK} onChange={e => setTopK(e.target.value)} /></Field>
      </div>
      <Field label="多指标说明">
        <textarea name="raw_spec" className="field tg-batch-spec" rows={8} maxLength={200000} required value={spec}
          readOnly={fileJob.busy} onChange={e => { setSpec(e.target.value); revoke() }}
          placeholder="粘贴 CSV、Markdown 表格、编号清单或 JSON 数组。请写明指标名称、口径、单位、维度和上游依赖。" />
      </Field>
      <div className="tg-gov-heading tg-meta"><span>每个计划最多 100 个指标</span><span>{spec.length} / 200,000 字</span></div>
      <ErrorLine message={display(fileJob.error)} />
      <fieldset className="tg-toggles">
        <legend>拆解方式</legend>
        <label><input type="radio" name="decomposition" checked={!ai} onChange={() => { setAi(false); setConsent({}) }} />本地规则极速拆解（零模型调用）</label>
        <label><input type="radio" name="decomposition" checked={ai} onChange={() => setAi(true)} />AI 辅助拆解（需显式模型授权）</label>
      </fieldset>
      {ai && <>
        <p className="tg-gov-banner" data-tone="accent">本次仅用模型拆解指标说明。生成计划不会启动学习或读取业务行。</p>
        <ModelChoice providers={providers} value={consent} change={setConsent} />
      </>}
      <ErrorLine message={error} />
      <div><button type="submit" className="btn btn-primary" disabled={!valid}><GitBranch size={15} aria-hidden />生成批量计划</button></div>
    </SectionCard>
  </form>
}

function Overview({ batch }: { batch: Batch }) {
  const s = batch.summary
  return <>
    <KpiStrip label="批量建模概览">
      <KpiCard label="总指标数" value={s.total} meta={s.layers + ' 层 · ' + display(batch.zone)}
        icon={<Network size={16} aria-hidden />} />
      <KpiCard label="覆盖数据库" value={s.distinct_databases} meta={s.ready_to_launch + ' 项可启动'}
        icon={<Database size={16} aria-hidden />} />
      <KpiCard label="原子层 / 复合层" value={s.leaf + ' / ' + s.composite} meta={s.in_progress + ' 项学习中'}
        icon={<Layers size={16} aria-hidden />} />
      <KpiCard label="待处理 / 已发布" value={s.needs_action + ' / ' + s.published} meta={s.failed + ' 项失败'}
        tone={s.needs_action || s.failed ? 'warn' : s.published ? 'positive' : 'neutral'} icon={<Inbox size={16} aria-hidden />} />
    </KpiStrip>
    {!!batch.conformed_dimensions.length && <div className="tg-line" aria-label="一致性维度">
      <strong>一致性维度</strong>
      {batch.conformed_dimensions.map(d => <StatusPill key={d.key} tone={d.conflict ? 'caution' : 'neutral'}>
        {display(d.label) || display(d.key)}{d.label && d.label !== d.key && ' · ' + display(d.key)}
        {d.conflict ? ' · ' + (typeof d.conflict === 'string' ? display(d.conflict) : '单位或类型冲突') : ''}
      </StatusPill>)}
    </div>}
    {!!batch.warnings.length && <aside className="tg-gov-banner" data-tone="caution" role="alert" aria-label="计划提醒">
      {batch.warnings.map((w, i) => <div key={i}>
        <AlertTriangle size={15} aria-hidden /> {warningLabels[w.code] || '请核对计划'}
        {w.metric_key && ' · ' + display(w.metric_key)}　{display(w.message)}
      </div>)}
    </aside>}
  </>
}

function LeafTables({ item, sources, selected, change, save, link, releases, dirty }: {
  item: Metric; sources: Source[]; selected: TableRef[]; change: (next: TableRef[]) => void
  save: (body: { re_retrieve: true } | { selected_sources: TableRef[] }) => void
  link: (release: string) => void; releases: Release[]; dirty: boolean
}) {
  const [dbId, setDbId] = useState('')
  const [table, setTable] = useState('')
  const [release, setRelease] = useState('')
  const editable = canEdit(item)
  const full = selected.length >= tableLimit
  const includes = (row: TableRef) => selected.some(t => sameTable(t, row))
  const toggle = (row: TableRef) => {
    if (!editable) return
    if (includes(row)) change(selected.filter(t => !sameTable(t, row)))
    else if (!full) change([...selected, { source_id: row.source_id, table: row.table }])
  }
  const db = sources.find(s => s.id === dbId)
  const manual = { source_id: dbId, table }
  const candidates = item.recommended_sources.filter(t => !restricted(t.table) && !restricted(t.source_id))
  const extra = selected.filter(t => !candidates.some(c => sameTable(c, t)))
  const tables = db?.tables.filter(t => !restricted(t.table)) ?? []
  const addable = !full && tables.some(t => t.table === table) && !includes(manual)
  return <>
    <div className="tg-gov-heading">
      <strong><Table2 size={14} aria-hidden /> 推荐表</strong>
      <div className="tg-gov-chips" aria-live="polite">
        {dirty && <StatusPill tone="caution">选表未保存</StatusPill>}
        <StatusPill tone={full ? 'caution' : 'accent'}>已选 {selected.length} / 12 张表</StatusPill>
      </div>
    </div>
    {editable && full && <p className="tg-gov-banner" data-tone="caution" role="status">
      每个原子指标最多选择 12 张表。请先取消一张，再添加其他表。
    </p>}
    <ul className="tg-batch-tables" aria-label={display(item.name) + '的推荐与已选表'}>
      {[...candidates, ...extra].map((row, i) => {
        const candidate = candidates[i]
        const checked = includes(row)
        const dbName = candidate?.source_name || sources.find(s => s.id === row.source_id)?.name || row.source_id
        const columns = candidate?.matched_columns.filter(c => !restricted(c)) ?? []
        return <li key={tableKey(row)}>
          <label>
            <input type="checkbox" name="selected_sources" checked={checked} disabled={!editable || (full && !checked)}
              aria-label={display(dbName) + ' · ' + display(row.table)} onChange={() => toggle(row)} />
            <span className="tg-batch-table-name">
              <span>{candidate && <span className="tg-batch-rank">{i + 1}</span>}{display(dbName)} · <code>{display(row.table)}</code></span>
              {candidate?.label && <small>{display(candidate.label)}</small>}
            </span>
            <span className="tg-batch-matches">
              {candidate && <span>{candidate.reasons.map(display).join(' · ')}</span>}
              {!!columns.length && <small>匹配列　{columns.map(display).join('、')}</small>}
            </span>
            <StatusPill tone={candidate ? 'accent' : 'neutral'}>{candidate ? candidate.score + ' 分' : '手动选表'}</StatusPill>
          </label>
        </li>
      })}
    </ul>
    {!candidates.length && <p className="tg-meta">暂无推荐表。{editable && '可从跨库目录手动添加，或重新召回。'}</p>}
    {editable && <>
      <div className="tg-batch-picker">
        <Field label="数据库"><select className="field" name="source_id" value={dbId}
          onChange={e => { setDbId(e.target.value); setTable('') }}>
          <option value="">从跨库目录选择</option>
          {sources.filter(s => !restricted(s.id)).map(s => <option key={s.id} value={s.id}>{display(s.name)}</option>)}
        </select></Field>
        <Field label="数据表"><select className="field" name="table" value={table} disabled={!db} onChange={e => setTable(e.target.value)}>
          <option value="">选择数据表</option>
          {tables.map(t => <option key={t.table} value={t.table} disabled={includes({ source_id: dbId, table: t.table })}>
            {t.table}{t.label && ' · ' + display(t.label)}
          </option>)}
        </select></Field>
        <button className="btn btn-sm" type="button" disabled={!addable}
          onClick={() => { if (addable) { toggle(manual); setTable('') } }}><Plus size={14} aria-hidden />添加表</button>
        <button className="btn btn-sm" type="button" disabled={dirty}
          onClick={() => save({ re_retrieve: true })}><RefreshCw size={14} aria-hidden />重新召回推荐表</button>
        <button className="btn btn-sm btn-primary" type="button" disabled={!dirty || selected.length > tableLimit}
          onClick={() => save({ selected_sources: selected.map(({ source_id, table }) => ({ source_id, table })) })}>保存选表</button>
      </div>
      {dirty && <button className="tg-link tg-batch-revert" type="button" onClick={() => change(item.selected_sources)}>撤销选表更改</button>}
      {!!releases.length && <div className="tg-batch-picker">
        <Field label="同一时区的已发布指标"><select className="field" name="release_id" value={release} onChange={e => setRelease(e.target.value)}>
          <option value="">选择生效版本</option>
          {releases.map(r => <option key={r.release_id} value={r.release_id}>{display(r.name)} · v{r.version}</option>)}
        </select></Field>
        <button type="button" className="btn btn-sm" disabled={dirty || !releases.some(r => r.release_id === release)}
          onClick={() => link(release)}><Link2 size={14} aria-hidden />绑定已有发布</button>
      </div>}
    </>}
  </>
}

function Dependencies({ item, items }: { item: Metric; items: Metric[] }) {
  return <>
    <div className="tg-line" aria-label="上游依赖">
      <strong><GitBranch size={15} aria-hidden /> 上游指标</strong>
      {item.depends_on.map(key => {
        const source = items.find(m => m.metric_key === key)
        const published = source?.status === 'published' && !!source.release_id
        return <StatusPill key={key} tone={published ? 'good' : 'caution'}>
          {display(source?.name)}{source && ' · '}{display(key)} · {published ? '已发布' : '待发布'}
        </StatusPill>
      })}
      {item.external_release_ids.map(id => <StatusPill key={id}>外部发布 · {display(id)}</StatusPill>)}
    </div>
    <p>复合指标零物理表选源，待全部上游发布后自动解锁。</p>
  </>
}

function ReviewInbox({ inbox, review, prepare }: {
  inbox: Batch['inbox']; review: Review; prepare: (entry: Entry) => void
}) {
  const action = (entry: Entry, group: typeof groups[number]) => {
    const { study_id, draft_id } = entry
    if (!group.launch && draft_id)
      return <button type="button" className="btn btn-sm" onClick={() => review(draft_id)}>审核草案</button>
    if (!group.launch && study_id) return <StudyLink id={study_id} label={group.action} />
    return <button type="button" className="btn btn-sm" onClick={() => prepare(entry)}>{group.action}</button>
  }
  return <div className="tg-stack" aria-label="集中审签待办">
    {groups.map(group => {
      const entries = group.keys.flatMap(key => inbox[key] ?? [])
      return <SectionCard key={group.title} title={group.title} label={group.title} className="tg-batch-group"
        badge={<StatusPill tone={entries.length ? 'accent' : 'neutral'}>{entries.length} 项</StatusPill>}>
        {!!entries.length && <ul>
          {entries.map(entry => <li className="tg-gov-heading" key={entry.item_id}>
            <div>
              <div className="tg-line"><strong>{display(entry.name)}</strong><StatusPill>Layer {entry.layer}</StatusPill></div>
              <p>{display(entry.summary) || states[entry.status]?.[0]}</p>
            </div>
            {action(entry, group)}
          </li>)}
        </ul>}
      </SectionCard>
    })}
  </div>
}

type Launch = ({ layer: number } | { item_ids: string[] }) & {
  consent: Data; share_trial: boolean; share_values: boolean; observed_only: boolean
  max_items?: number; expected_plan_digest?: string
}

function LaunchPanel({ providers, batch, checked, edits, results, launch, error }: {
  providers: Data[]; batch: Batch; checked: string[]; edits: Record<string, TableRef[]>
  results: Outcome[]; launch: (body: Launch) => void; error: string
}) {
  const [consent, setConsent] = useState<Data>({})
  const [trial, setTrial] = useState(false)
  const [values, setValues] = useState(false)
  const [observed, setObserved] = useState(false)
  const changeConsent = (choice: Data) => { setConsent(choice); setTrial(false); setValues(false) }
  // A refreshed plan can carry new tables or upstream releases. Never reuse approval across plans.
  useEffect(() => {
    setConsent(prev => ({ ...prev, approved: false }))
    setTrial(false)
    setValues(false)
  }, [batch])
  const allowed = approved(consent, providers)
  const available = batch.items.filter(item => item.can_launch === true)
  const layer = Math.min(...available.map(m => m.layer))
  const wave = available.filter(m => m.layer === layer)
  const unsaved = wave.some(m => edits[m.id])
  const blocked = checked.some(id => edits[id])
  const start = (custom: boolean) => {
    if (!allowed || (custom ? !checked.length || blocked : !wave.length || unsaved)) return
    const count = custom ? checked.length : wave.length
    launch({ ...(custom ? { item_ids: checked } : { layer }), consent, observed_only: observed,
      share_trial: trial, share_values: values,
      ...(count > 10 && { max_items: Math.min(count, waveLimit) }),
      ...(batch.plan_digest && { expected_plan_digest: batch.plan_digest }) })
    changeConsent({ ...consent, approved: false })
  }
  return <SectionCard title="按层并发启动学习" label="按层并发启动学习" icon={<Play size={18} aria-hidden />}
    subtitle="按层启动不受列表筛选影响。每项单独创建学习任务，澄清、试算和双步签审仍需逐项完成。">
    <ModelChoice providers={providers} value={consent} change={changeConsent} learning />
    <div className="tg-stack tg-batch-options">
      <label className="tg-pick"><input type="checkbox" name="observed_only" checked={observed}
        onChange={e => { setObserved(e.target.checked); changeConsent({ ...consent, approved: false }) }} />
        只探索可见记录。这些任务无法正式登记、送审或发布。</label>
      {allowed && <>
        <label className="tg-pick"><input type="checkbox" name="share_trial" checked={trial} onChange={e => setTrial(e.target.checked)} />
          另行授权模型读取试算比较结论、失败类别与缺口数量，不含明细样件</label>
        <label className="tg-pick"><input type="checkbox" name="share_values" checked={values} onChange={e => setValues(e.target.checked)} />
          另行授权模型只读探查所选表，读取有限实际取值、统计摘要与反例样件</label>
      </>}
    </div>
    {(unsaved || blocked) && <p role="status" className="tg-gov-banner" data-tone="caution">请先保存或撤销待启动指标的选表更改。</p>}
    {(wave.length > waveLimit || checked.length === waveLimit) &&
      <p>单次最多启动 {waveLimit} 项。剩余指标请分批启动。</p>}
    <div className="tg-line">
      {!!checked.length && <button type="button" className="btn" disabled={!allowed || blocked}
        onClick={() => start(true)}>启动已勾选指标 ({checked.length})</button>}
      {wave.length ? <button type="button" className="btn btn-primary" disabled={!allowed || unsaved}
        onClick={() => start(false)}><Play size={14} aria-hidden />一键启动当前可执行层（Layer {layer} · {Math.min(wave.length, waveLimit)} 项）</button>
        : <p role="status">暂无可启动指标。请核对选表及上游发布状态，或刷新进度。</p>}
    </div>
    <ErrorLine message={error} />
    {!!results.length && <div role="status" className="tg-stack tg-batch-results">
      <h3>本次启动结果</h3>
      <ul aria-label="逐项启动结果">
        {results.map(row => <li className="tg-line" key={row.item_id}>
          <strong>{display(row.metric_key)}</strong>
          {row.outcome === 'launched' ? <>
            <StatusPill tone="good">已启动</StatusPill>
            {row.study_id && <StudyLink id={row.study_id} label={'打开学习任务 · ' + display(row.study_id)} />}
          </> : <><StatusPill tone="danger">失败</StatusPill><span>{display(row.error)}</span></>}
        </li>)}
      </ul>
    </div>}
  </SectionCard>
}

function Workspace({ batch, sources, releases, providers, review, run, update, error, inbox, setInbox }: {
  batch: Batch; sources: Source[]; releases: Release[]; providers: Data[]; review: Review; run: Run
  update: (batch: Batch) => void; error: (target: string) => string; inbox: boolean; setInbox: (show: boolean) => void
}) {
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('all')
  const [edits, setEdits] = useState<Record<string, TableRef[]>>({})
  const [chosen, setChosen] = useState<string[]>([])
  const [results, setResults] = useState<Outcome[]>([])
  const launchArea = useRef<HTMLDivElement>(null)
  const items = [...batch.items].sort((a, b) => a.layer - b.layer)
  const available = items.filter(m => m.can_launch === true)
  const checked = chosen.filter(id => available.some(m => m.id === id))
  const toggle = (id: string) => setChosen(checked.includes(id) ? checked.filter(k => k !== id) : [...checked, id])
  const prepare = (entry: Entry) => {
    if (!available.some(item => item.id === entry.item_id)) {
      setInbox(false)
      setFilter('all')
      setQuery(entry.metric_key)
      return
    }
    if (!checked.includes(entry.item_id) && checked.length < waveLimit) toggle(entry.item_id)
    launchArea.current?.focus()
    launchArea.current?.scrollIntoView?.({ block: 'start' })
  }
  const setTables = (item: Metric, selected: TableRef[]) => {
    const saved = item.selected_sources
    setEdits(prev => {
      const next = { ...prev }
      if (selected.length === saved.length && selected.every(row => saved.some(t => sameTable(row, t)))) delete next[item.id]
      else next[item.id] = selected
      return next
    })
  }
  const path = batchPath(batch.id)
  const modify = (item: Metric, body: Data) => run(item.id, async () => {
    const url = path + '/items/' + encodeURIComponent(item.id)
    const next = body.release_id ? await send<Batch>(url + '/link-release', body) : await patch<Batch>(url, body)
    setTables(item, item.selected_sources)
    update(next)
  })
  const launch = (body: Launch) => run('launch', async () => {
    setResults([])
    const response = await send<{ batch: Batch; results: Outcome[] }>(path + '/launch', body)
    update(response.batch)
    setResults(response.results)
    setChosen([])
  })
  const search = query.trim().toLowerCase()
  const dbNames = (item: Metric) => {
    const draft = canEdit(item) && edits[item.id]
    const ids = new Set(draft ? draft.map(t => t.source_id) :
      [...(item.diagnostics?.cross_db_sources ?? []), ...item.selected_sources.map(t => t.source_id)])
    return [...ids].map(id => display(sources.find(s => s.id === id)?.name ||
      item.recommended_sources.find(c => c.source_id === id)?.source_name || id))
  }
  const visible = items.filter(m => {
    const match = filter === 'all' || (filter === 'ready' ? m.can_launch === true : filter === 'action' ? pending.has(m.status)
      : filter === 'leaf' || filter === 'composite' ? m.kind === filter : m.status === filter)
    return match && (!search || [m.name, m.metric_key, ...dbNames(m), ...m.recommended_sources.map(c => c.source_name)]
      .some(value => display(value).toLowerCase().includes(search)))
  })
  const published = releases.filter(r => r.graph_format === 'tallygraph/2' && r.active && !r.paused &&
    r.calendar?.zone === batch.zone && !restricted(r.release_id))
  return <>
    <Overview batch={batch} />
    <div className="tg-gov-heading">
      <div className="tg-segmented" role="group" aria-label="批量计划视图">
        <button type="button" aria-pressed={!inbox} onClick={() => setInbox(false)}><GitBranch size={15} aria-hidden />分层 DAG 与选表</button>
        <button type="button" aria-pressed={inbox} onClick={() => setInbox(true)}><Inbox size={15} aria-hidden />集中审签收件箱</button>
      </div>
      <button type="button" className="tg-link" onClick={() => launchArea.current?.focus()}>前往按层启动 · 已勾选 {checked.length} 项</button>
    </div>
    {inbox ? <ReviewInbox inbox={batch.inbox} review={review} prepare={prepare} /> : <>
      <FilterBar query={query} onQuery={setQuery} placeholder="搜索指标名称、键名或数据库"
        options={filters} active={filter} onSelect={setFilter} countText={visible.length + ' / ' + items.length + ' 个指标'} />
      {!visible.length && <EmptyState icon={<SearchX size={20} aria-hidden />} title="没有匹配的指标"
        action={<button type="button" className="tg-link" onClick={() => { setQuery(''); setFilter('all') }}>清除筛选</button>} />}
      {visible.map(item => {
        const [state, tone] = states[item.status] ?? ['待核对', 'neutral']
        const leaf = item.kind === 'leaf'
        const dirty = canEdit(item) && !!edits[item.id]
        return <article className="tg-section-card tg-batch-item" key={item.id} aria-label={display(item.name)}>
          <div className="tg-gov-heading">
            <div className="tg-line">
              <h3>{display(item.name)}</h3><code>{display(item.metric_key)}</code>
              <StatusPill tone="accent">Layer {item.layer}</StatusPill>
              <StatusPill>{leaf ? '原子指标' : '复合指标'}</StatusPill>
              {item.unit && <StatusPill>{display(item.unit)}</StatusPill>}
              <StatusPill tone={tone}>{state}</StatusPill>
            </div>
            {item.can_launch === true && <label className="tg-pick">
              <input type="checkbox" name="item_ids" aria-label={'勾选启动 ' + display(item.name)} checked={checked.includes(item.id)}
                disabled={checked.length >= waveLimit && !checked.includes(item.id)} onChange={() => toggle(item.id)} />勾选启动
            </label>}
          </div>
          <div className="tg-line tg-batch-badges">
            {dbNames(item).map((name, i) => <StatusPill key={i} icon={<Database size={12} aria-hidden />}>{name}</StatusPill>)}
            {item.release_id && <StatusPill tone="good">发布版本 · {display(item.release_id)}</StatusPill>}
            {item.study_id && <StudyLink id={item.study_id} />}
            {item.draft_id && <button type="button" className="btn btn-sm" onClick={() => review(item.draft_id!)}>审核草案</button>}
          </div>
          {item.blocked_reason && <p className="tg-gov-banner" data-tone="caution">{display(item.blocked_reason)}</p>}
          {item.last_error && <ErrorLine message={display(item.last_error) + (item.can_launch ? ' · 可勾选此项重试' : ' · 暂不可重试，请核对启动条件')} />}
          {leaf ? <LeafTables item={item} sources={sources} selected={dirty ? edits[item.id] : item.selected_sources}
            dirty={dirty} change={next => setTables(item, next)} save={body => modify(item, body)}
            releases={published} link={release_id => modify(item, { release_id })} /> :
            <Dependencies item={item} items={items} />}
          <ErrorLine message={error(item.id)} />
        </article>
      })}
    </>}
    <div className="tg-batch-launch" ref={launchArea} tabIndex={-1}>
      <LaunchPanel providers={providers} batch={batch} checked={checked} edits={edits}
        results={results} launch={launch} error={error('launch')} />
    </div>
  </>
}

export function BatchModeling({ catalog, refresh = 0, review, initialId = '', onSelect }: {
  catalog?: Catalog; refresh?: number; review: Review; initialId?: string; onSelect?: (id: string) => void
}) {
  const [id, setId] = useState(initialId)
  const [batch, setBatch] = useState<Batch>()
  const [inbox, setInbox] = useState(false)
  const [sync, setSync] = useState(0)
  const [listVersion, setListVersion] = useState(0)
  const [target, setTarget] = useState('')
  const job = useJob()
  const tick = refresh + sync
  const directory = useRemote<Directory>(base + '/catalog', tick)
  const plans = useRemote<{ batches: BatchInfo[] }>(batches, tick + listVersion)
  const learning = useRemote<{ providers: Data[] }>('/learning', tick)
  const published = useRemote<Catalog>(!catalog || sync > 0 ? '/catalog' : null, tick)
  const providers = (learning.data?.providers ?? []).filter(p => ![p.id, p.name, p.host, p.model].some(restricted))
  const choices = (plans.data?.batches ?? []).filter(row => !restricted(row.id))
  const run: Run = (target, action) => void job.run(async () => {
    setTarget(target)
    await action()
  })
  const error = (key: string) => key === target ? display(job.error) : ''
  const update = (next: Batch) => setBatch(screenDisclosure(next).value as Batch)
  const load = (key: string) => run('load', async () => {
    try { update(await read<Batch>(batchPath(key))) }
    catch (e) { setBatch(undefined); throw e }
  })
  const select = (key: string, created?: Batch) => {
    job.clear()
    setInbox(false)
    setId(key)
    onSelect?.(key)
    if (created) update(created)
    else {
      setBatch(undefined)
      if (key) load(key)
    }
  }
  // Reopen the last plan when returning from a study or draft. The page refresh also syncs live studies.
  useEffect(() => {
    if (id) load(id)
  }, [refresh])
  const create = (body: Data) => run('create', async () => {
    const next = await send<Batch>(batches, body)
    select(next.id, next)
    setListVersion(n => n + 1)
  })
  const step = !batch ? 0 : inbox || batch.summary.needs_action || batch.summary.published === batch.summary.total
    ? 3 : batch.summary.in_progress || batch.summary.failed || batch.summary.published || target === 'launch' ? 2 : 1
  return <fieldset className="tg-stack tg-batch-workspace" aria-label="批量跨库建模" disabled={job.busy} aria-busy={job.busy}>
    <div className="tg-section-card tg-gov-study-head">
      <div className="tg-line">
        <h2><Network size={19} aria-hidden /> 批量跨库建模</h2>
        <select className="field" aria-label="选择批量计划" name="batch" value={id} onChange={e => select(e.target.value)}>
          <option value="">新计划</option>
          {batch && !restricted(batch.id) && !choices.some(b => b.id === batch.id) && <option value={batch.id}>{display(batch.name)}</option>}
          {choices.map(b => <option value={b.id} key={b.id}>{display(b.name)} · {display(b.zone)}</option>)}
        </select>
        <button type="button" className="btn" disabled={!id} onClick={() => select('')}><Plus size={14} aria-hidden />新建批量计划</button>
        <button type="button" className="btn" onClick={() => { setSync(n => n + 1); if (id) load(id) }}>
          <RefreshCw size={14} aria-hidden />刷新进度
        </button>
      </div>
      <LifecycleStepper label="批量跨库建模流程" steps={steps.map((s, i) => ({
        ...s, id: s.label, state: i === step ? 'current' : i < step ? 'done' : 'upcoming',
      }))} />
    </div>
    <ErrorLine message={error('load') || display(directory.error || plans.error || learning.error || published.error)} />
    {job.busy && <p role="status">正在处理本次请求…</p>}
    {!id && <CreatePlan directory={directory.data} providers={providers} create={create} error={error('create')} />}
    {batch && <Workspace key={batch.id} batch={batch} sources={directory.data?.sources ?? []}
      releases={published.data?.releases ?? catalog?.releases ?? []} providers={providers} run={run}
      update={update} error={error} review={review} inbox={inbox} setInbox={setInbox} />}
  </fieldset>
}
