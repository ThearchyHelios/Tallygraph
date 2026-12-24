import { useEffect, useMemo, useState } from 'react'
import { BookOpen, Check, ChevronLeft, Search, X } from 'lucide-react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import clsx from 'clsx'
import { businessDefinitions, type BusinessDefinition, type DefinitionSummary } from '../../api/businessDefinitions'
import { DefinitionMaintenance } from './DefinitionMaintenance'
import { MetricBrowser } from './MetricBrowser'
import { fromDefinition } from './metricHierarchy'
import { DefinitionOverview } from './DefinitionOverview'
import { DefinitionRequests, NewRequest } from './DefinitionRequests'
import { Modal, PageHeader, Spinner } from '../../components/ui'
import { useAtLeast, usePrincipal } from '../../store/auth'

const fields = [
  ['inclusion', '哪些记录计入'], ['subject', '统计对象'], ['calculation', '计算方式'], ['unit', '单位'],
  ['date_basis', '日期依据'], ['calendar', '提问日期与切日'], ['grain', '统计粒度'], ['dimensions', '可按什么细分'],
  ['definition', '业务说明与用途'], ['inclusions', '适用场景'], ['exclusions', '不适用场景'],
  ['example', '正例'], ['counterexample', '反例'], ['original_definition', '原有说明'], ['original_owner', '原有负责人'], ['source', '数据来源'], ['owner', '负责人'], ['notes', '使用说明'],
] as const

export function definitionLabel(d: Pick<DefinitionSummary, 'kind' | 'origin' | 'release_level' | 'caption' | 'edition' | 'revision_number'>) {
  // Historical answers can lack ownership metadata. Do not infer that those metrics are independent.
  const source = d.kind === 'published' ? '工作流已发布口径'
    : d.origin === 'modeling' ? '建模发布的指标' : d.origin === 'independent' ? '独立指标' : '指标'
  const level = d.release_level === 'governed' ? '受管发布' : d.release_level === 'published'
    ? '普通发布' : d.release_level === 'unknown' ? '发布级别未记录' : ''
  return [source, level, d.caption, '版本 ' + d.edition, d.revision_number && '修订 ' + d.revision_number]
    .filter(Boolean).join(' · ')
}

export function DefinitionComparison({ items, compact = false }: { items: BusinessDefinition[]; compact?: boolean }) {
  const [differences, setDifferences] = useState(false)
  const [expanded, setExpanded] = useState(!compact)
  const comparing = items.length > 1
  const rows = fields.map(([key, label]) => {
    const values = items.map(d => Array.isArray(d[key]) ? d[key].join('、') : d[key])
    const changed = comparing && new Set(values).size > 1
    return { key, label, values, changed, incomplete: values.some(v => !v) }
  }).filter(row => !['inclusions','exclusions','example','counterexample','original_definition','original_owner','notes'].includes(row.key) || row.values.some(Boolean))
  const changes = rows.filter(r => r.changed && !r.incomplete)
  const missing = rows.some(r => r.incomplete && r.key !== 'notes')
  return (
    <section data-definition-comparison="" className="min-w-0 text-xs leading-relaxed">
      {comparing && (
        <div className="mb-2 flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 flex-1 basis-48">
            <p className="font-medium">{changes.length
              ? changes.map(r => '“' + r.label + '”').join('、') + '的说明不同。'
              : '已填写的说明未显示差异，不能据此认定结果相同。'}</p>
            {missing && <p className="text-dim">缺少说明的项目需向维护者核对，不能视为两边相同。</p>}
          </div>
          {expanded && <label className="flex shrink-0 cursor-pointer items-center gap-1.5 text-dim">
            <input type="checkbox" checked={differences} onChange={e => setDifferences(e.target.checked)} />
            只看差异和缺项
          </label>}
        </div>
      )}
      <table className="w-full table-fixed border-separate border-spacing-0 break-words rounded-lg border text-left"
             aria-label={comparing ? '口径逐项对比' : '口径详情'}>
        <thead>
          <tr>
            <th scope="col" className="w-[24%] bg-soft p-2 align-top font-medium text-dim sm:w-28">核对项目</th>
            {items.map(item => (
              <th scope="col" key={item.ref} className="border-l bg-soft p-2 align-top font-semibold">
                {compact ? items.indexOf(item) === 0 ? '甲 · ' : '乙 · ' : null}{item.name}
                <span className="mt-1 block text-2xs font-normal text-dim">{definitionLabel(item)}</span>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.filter(row => expanded ? !comparing || !differences || row.changed || row.incomplete
            : ['inclusion', 'calculation', 'date_basis'].includes(row.key) || row.changed).map(row => (
            <tr key={row.key} className={clsx(row.changed && !row.incomplete && 'bg-accent-soft')}>
              <th scope="row" className="border-t p-2 align-top font-medium text-dim">
                {row.label}
                {row.changed && <span className="block text-2xs text-[var(--accent)]">{row.incomplete ? '待核对' : '不同'}</span>}
              </th>
              {row.values.map((v, i) => (
                <td key={items[i].ref} className="border-l border-t p-2 align-top">
                  {v || <span className="text-faint">未说明</span>}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {compact && <button className="mt-1.5 text-[var(--accent)] hover:underline" type="button"
        aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? '收起完整说明' : '查看完整说明'}
      </button>}
    </section>
  )
}

export function DefinitionChoices({ turnId, options, disabled, choose }: {
  turnId: string; options: string[]; disabled: boolean; choose: (label: string) => void
}) {
  const [items, setItems] = useState<(BusinessDefinition & { option: string })[]>()
  const [pair, setPair] = useState([0, 1])
  const [failed, setFailed] = useState(false)
  const [reload, setReload] = useState(0)
  const expected = JSON.stringify(options)
  useEffect(() => {
    let active = true
    setFailed(false)
    businessDefinitions.choices(turnId).then(({ items }) => {
      if (!active) return
      if (items.length < 2 || JSON.stringify(items.map(d => d.option)) !== expected) setFailed(true)
      else setItems(items)
    }, () => { if (active) setFailed(true) })
    return () => { active = false }
  }, [turnId, expected, reload])
  if (failed) return (
    <div role="alert" className="my-2 flex flex-wrap items-center gap-2 text-xs">
      无法确认这些口径仍然可用。请重新核对，或在当前范围重新提问。
      <button type="button" className="btn btn-xs" onClick={() => setReload(i => i + 1)}>重新核对</button>
    </div>
  )
  if (!items) return <div role="status" className="my-2 text-xs text-dim">正在核对口径和权限…</div>
  const shown = pair.map(i => items[i])
  return (
    <div role="group" aria-label="确认统计条件" className="my-2 min-w-0 space-y-2 text-xs">
      {items.length > 2 && (
        <div className="grid grid-cols-2 gap-2">
          {pair.map((current, side) => (
            <label className="min-w-0 text-dim" key={side}>
              {side ? '乙' : '甲'} · 从 {items.length} 项中选择对比
              <select value={current} className="mt-1 block w-full rounded border bg-panel p-1 text-fg"
                onChange={e => setPair(pair.map((v, i) => i === side ? Number(e.target.value) : v))}>
                {items.map((d, i) => (
                  <option key={d.ref} value={i} disabled={pair[1 - side] === i}>
                    第 {i + 1} 项 · {d.option}
                  </option>
                ))}
              </select>
            </label>
          ))}
        </div>
      )}
      <DefinitionComparison compact items={shown} />
      <div className="grid grid-cols-2 gap-2">
        {shown.map((item, i) => (
          <button type="button" key={item.ref} data-definition-pick={pair[i]}
            className="break-words rounded-md border px-3 py-2 text-left hover:bg-accent-soft disabled:opacity-50"
            disabled={disabled} onClick={() => choose(item.option)}>
            <span className="font-medium text-[var(--accent)]">
              {i ? '选择乙' : '选择甲'}{items.length > 2 && `（第 ${pair[i] + 1} 项）`}
            </span> · {item.option}
          </button>
        ))}
      </div>
      <p className="text-faint">选定后按原问题查询。若说明不足，请先向维护者确认。</p>
    </div>
  )
}

type UseDefinition = (item: BusinessDefinition) => void

type DirectoryView = {
  refs: string[]
  editing: boolean
  request?: 'disable' | 'delete'
  pending: boolean
  open: (query: string, pending: boolean, refs: string[], editing: boolean) => void
}

function GuideContents({ sourceIds, initial, onChoose, page }: {
  sourceIds: string[]; initial: string; onChoose?: UseDefinition; page?: DirectoryView
}) {
  const [query, setQuery] = useState(initial)
  const [index, setIndex] = useState<DefinitionSummary[]>()
  const [selected, setSelected] = useState<string[]>([])
  const [details, setDetails] = useState<BusinessDefinition[]>()
  const [failed, setFailed] = useState(false)
  const [reload, setReload] = useState(0)
  const [editing, setEditing] = useState(page?.editing ?? false)
  const [reading, setReading] = useState<string[] | undefined>(page?.refs.length ? page.refs : undefined)
  const [pending, setPending] = useState(page?.pending ?? false)
  const [focused, setFocused] = useState<string>()
  const directory = !!page
  const treeItems = useMemo(() => directory ? (index ?? []).filter(d => !pending || d.pending).map(fromDefinition) : [],
    [index, pending, directory])

  useEffect(() => {
    let active = true
    const receive = async () => {
      setFailed(false)
      if (reading) {
        const { items } = await businessDefinitions.describe(sourceIds, reading)
        if (active) setDetails(items)
      } else {
        const { items } = await businessDefinitions.index(sourceIds)
        if (active) {
          setIndex(items)
          setSelected(prev => prev.filter(ref => items.some(d => d.ref === ref)))
        }
      }
    }
    receive().catch(() => { if (active) setFailed(true) })
    return () => { active = false }
  }, [sourceIds, reading, reload])

  const open = (refs: string[], edit = false) => {
    if (page) return page.open(query, pending, refs, edit)
    setDetails(undefined)
    setEditing(edit)
    setReading(refs.length ? refs : undefined)
  }
  const back = () => {
    setIndex(undefined)
    setReload(n => n + 1)
    open([])
  }
  if (failed) return (
    <div role="alert" className="space-y-3 py-4 text-sm">
      <p>暂时无法读取口径。请检查网络、数据范围和使用权限，重新选择当前可用的版本。</p>
      <button className="btn btn-sm" type="button" onClick={back}>刷新目录</button>
    </div>
  )
  if (reading ? !details : !index) return <div className="flex items-center gap-2 p-5 text-sm" role="status"><Spinner size={14} />正在核对可用口径…</div>
  if (editing && details) return (
    <DefinitionMaintenance sourceIds={sourceIds} initial={details[0]} onBack={ref => open([ref])} />
  )
  if (page?.request && details?.length === 1) return <>
    <button className="btn btn-xs mb-3" type="button" onClick={() => open([details[0].ref])}>返回口径说明</button>
    <NewRequest target={details[0].ref} operation={page.request} />
    <DefinitionComparison items={details} />
  </>
  if (reading && details) return (
    <>
      <button className="btn btn-xs mb-3" type="button" onClick={back}><ChevronLeft size={13} />返回目录</button>
      {details.length === 1 && <div className="mb-3">
        <DefinitionOverview item={details[0]} label={definitionLabel(details[0])}
          edit={() => page ? open(reading, true) : setEditing(true)} choose={onChoose} />
      </div>}
      <DefinitionComparison items={details} />
      {onChoose && details.length > 1 && (
        <div className="mt-3 space-y-2 text-xs">
          <p className="text-dim">选好后回到提问框，写明时间和要查的内容。发送前可以取消选择。</p>
          <div className={clsx('grid gap-2', details.length > 1 && 'grid-cols-2')}>
            {details.map((item, i) => (
              <button key={item.ref} type="button" data-use-definition={item.kind}
                      className="rounded-lg border p-2 text-left hover:bg-accent-soft" onClick={() => onChoose(item)}>
                <span className="font-medium text-[var(--accent)]">
                  {i ? '用右侧口径提问' : '用左侧口径提问'}
                </span>
                <span className="mt-1 block break-words">{item.name} · {definitionLabel(item)}</span>
              </button>
            ))}
          </div>
        </div>
      )}
    </>
  )
  const needle = query.trim().normalize('NFKC').toLowerCase()
  const results = (index ?? []).filter(d => (!pending || d.pending) && [d.name, d.caption, ...d.aliases].some(
    word => word.normalize('NFKC').toLowerCase().includes(needle)))
  const matches = new Set(page ? results.map(d => d.ref) : [])
  const current = focused && matches.has(focused) ? focused : undefined
  const shown = current ? results.filter(d => d.ref === current) : results
  const focus = (ref?: string) => {
    if (ref && !matches.has(ref)) setQuery('')
    setFocused(ref)
  }
  return (
    <div className="space-y-3 text-xs">
      <p className="text-dim">在当前可用范围内，选一项查看说明，选两项对比统计规则。查看说明不会查询业务数据。</p>
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex min-w-0 flex-1 basis-48 items-center gap-2 rounded-md border px-2.5 py-1.5">
          <Search size={14} className="shrink-0 text-dim" />
          <input type="search" className="min-w-0 flex-1 bg-transparent outline-none"
                 aria-label="搜索业务口径" placeholder="搜索名称、别名或来源" value={query} onChange={e => { setQuery(e.target.value); setFocused(undefined) }} />
        </label>
        {selected.length > 0 && <button type="button" className="btn btn-xs" onClick={() => setSelected([])}>清除选择</button>}
        {page && <label className="flex items-center gap-1.5">
          <input type="checkbox" checked={pending} onChange={e => {
            setFocused(undefined)
            setPending(e.target.checked)
            setSelected([])
          }} />
          只看待审核（{index?.filter(d => d.pending).length}）
        </label>}
        <button type="button" className="btn btn-sm btn-primary" disabled={!selected.length} onClick={() => open(selected)}>
          {selected.length === 2 ? '对比两项' : '查看说明'}
        </button>
      </div>
      <div role="status" className="text-dim">找到 {results.length} 项 · 已选 {selected.length} 项</div>
      {page && selected.length > 0 && <ul aria-label="已选口径" className="flex flex-wrap gap-2">
        {selected.map(ref => {
          const item = index?.find(d => d.ref === ref)
          return item && <li key={ref} className="flex min-w-0 items-center gap-2 rounded border bg-panel py-1 pl-2 pr-1">
            <span className="min-w-0 break-words">{item.name} · <span className="text-dim">{definitionLabel(item)}</span></span>
            <button type="button" aria-label={'取消选择' + item.name + '（' + item.caption + '）'}
              className="shrink-0 rounded p-1 hover:bg-soft" onClick={() => setSelected(prev => prev.filter(x => x !== ref))}>
              <X size={13} aria-hidden/>
            </button>
          </li>
        })}
      </ul>}
      <MetricBrowser items={treeItems} matches={matches} focus={current} onFocus={focus} search={needle}>
        <div className={clsx('divide-y overflow-y-auto rounded-lg border bg-panel', !page && 'max-h-[49vh]')}>
          {!shown.length && <p className="p-4 text-center text-dim">{needle ? '没有匹配的口径，请换个名称或清空搜索。' :
            pending ? '当前没有待审核的建议。' : '当前范围没有可用的口径，请联系维护者确认授权。'}</p>}
          {shown.map(d => {
            const active = selected.includes(d.ref)
            return (
              <div key={d.ref} className="flex items-center">
              <button type="button" aria-pressed={active} disabled={!active && selected.length === 2}
                      className={clsx('flex min-w-0 flex-1 items-center gap-3 p-3 text-left hover:bg-soft disabled:opacity-60', active && 'bg-accent-soft')}
                      onClick={() => setSelected(current => active ? current.filter(x => x !== d.ref) : [...current, d.ref])}>
                <span className={clsx('flex size-4 shrink-0 items-center justify-center rounded border', active && 'text-[var(--accent)]')}>
                  {active && <Check size={12} aria-hidden />}
                </span>
                <span className="min-w-0 break-words">
                  <span className="block font-medium">{d.pending && <span className="mr-2 text-[var(--accent)]">待审核</span>}{d.name}{d.unit && '（' + d.unit + '）'}</span>
                  <span className="mt-0.5 block text-dim">{definitionLabel(d)}{d.aliases.length > 0 && ' · 又称' + d.aliases.join('、')}</span>
                </span>
              </button>
              {page && <button type="button" className="btn btn-xs mr-2 shrink-0" onClick={() => open([d.ref])}>
                查看详情
              </button>}
              </div>
            )
          })}
        </div>
      </MetricBrowser>
    </div>
  )
}

const ALL_SOURCES: string[] = []

/** Uses the same scoped read and maintenance calls as the question dialog, including on a deep link. */
export function DefinitionDirectory() {
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const builder = useAtLeast('builder')
  const principal = usePrincipal()
  const refs = params.getAll('ref')
  if (params.has('request') || params.get('requests') === '1'
    || (params.get('action') === 'request' && params.get('operation') === 'restore')) return <DefinitionRequests />
  const view: DirectoryView = {
    refs, editing: refs.length === 1 && params.get('action') === 'maintain', pending: params.get('pending') === '1',
    request: refs.length === 1 && params.get('action') === 'request'
      ? (params.get('operation') === 'delete' ? 'delete' : 'disable') : undefined,
    open: (q, pending, selected, editing) => {
      const next = new URLSearchParams()
      if (q) next.set('q', q)
      if (pending) next.set('pending', '1')
      for (const ref of selected) next.append('ref', ref)
      if (editing) next.set('action', 'maintain')
      setParams(next, {replace: view.editing})
    },
  }
  return <div className="flex h-full min-w-0 flex-col" data-definition-directory="">
    <PageHeader icon={<BookOpen size={14} />} title="指标目录" subtitle="按当前权限查看可用指标和业务口径"
      actions={<>
        <Link className="btn btn-xs" to="/metrics?requests=1">申请记录</Link>
        {builder && <Link className="btn btn-xs" to="/ledger/calibers">指标管理</Link>}
      </>} />
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-6xl p-3 sm:p-5">
        <GuideContents key={JSON.stringify([principal?.username, principal?.role, params.toString()])}
          sourceIds={ALL_SOURCES} initial={params.get('q') ?? ''} page={view}
          onChoose={builder || principal?.user_can_chat
            ? item => navigate('/chat?definition=' + encodeURIComponent(item.ref)) : undefined} />
      </div>
    </div>
  </div>
}

export function DefinitionGuide({ sourceIds = ALL_SOURCES, initial = '', onChoose }: {
  sourceIds?: string[]; initial?: string; onChoose?: UseDefinition
}) {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button type="button" className="btn btn-xs shrink-0" data-definition-guide="" onClick={() => setOpen(true)}>
        <BookOpen size={13} aria-hidden />查口径
      </button>
      <Modal open={open} onClose={() => setOpen(false)} title="查看与对比口径" width={760}>
        {open && <GuideContents key={JSON.stringify(sourceIds)} sourceIds={sourceIds} initial={initial}
          onChoose={onChoose && (item => { setOpen(false); onChoose(item) })} />}
      </Modal>
    </>
  )
}
