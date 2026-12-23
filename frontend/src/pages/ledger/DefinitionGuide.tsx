import { useEffect, useState } from 'react'
import { BookOpen, Check, ChevronLeft, Search } from 'lucide-react'
import clsx from 'clsx'
import { businessDefinitions, type BusinessDefinition, type DefinitionSummary } from '../../api/businessDefinitions'
import { Modal, Spinner } from '../../components/ui'

const fields = [
  ['inclusion', '哪些记录计入'], ['subject', '统计对象'], ['calculation', '计算方式'], ['unit', '单位'],
  ['date_basis', '日期依据'], ['calendar', '提问日期与切日'], ['grain', '统计粒度'], ['dimensions', '可按什么细分'],
  ['definition', '业务说明与用途'], ['source', '数据来源'], ['owner', '负责人'], ['notes', '使用说明'],
] as const

export function definitionLabel(d: DefinitionSummary) {
  return (d.kind === 'published' ? '已发布口径' : '独立指标') + (d.caption ? ' · ' + d.caption : '') + ' · 版本 ' + d.edition
}

export function DefinitionComparison({ items }: { items: BusinessDefinition[] }) {
  const [differences, setDifferences] = useState(false)
  const comparing = items.length > 1
  const rows = fields.map(([key, label]) => {
    const values = items.map(d => Array.isArray(d[key]) ? d[key].join('、') : d[key])
    const changed = comparing && new Set(values).size > 1
    return { key, label, values, changed, incomplete: values.some(v => !v) }
  }).filter(row => row.key !== 'notes' || row.values.some(Boolean))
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
          <label className="flex shrink-0 cursor-pointer items-center gap-1.5 text-dim">
            <input type="checkbox" checked={differences} onChange={e => setDifferences(e.target.checked)} />
            只看差异和缺项
          </label>
        </div>
      )}
      <table className="w-full table-fixed border-separate border-spacing-0 break-words rounded-lg border text-left"
             aria-label={comparing ? '口径逐项对比' : '口径详情'}>
        <thead>
          <tr>
            <th scope="col" className="w-[24%] bg-soft p-2 align-top font-medium text-dim sm:w-28">核对项目</th>
            {items.map(item => (
              <th scope="col" key={item.ref} className="border-l bg-soft p-2 align-top font-semibold">
                {item.name}
                <span className="mt-1 block text-2xs font-normal text-dim">{definitionLabel(item)}</span>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.filter(row => !comparing || !differences || row.changed || row.incomplete).map(row => (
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
    </section>
  )
}

function GuideContents({ sourceIds, initial }: { sourceIds: string[]; initial: string }) {
  const [query, setQuery] = useState(initial)
  const [index, setIndex] = useState<DefinitionSummary[]>()
  const [selected, setSelected] = useState<string[]>([])
  const [details, setDetails] = useState<BusinessDefinition[]>()
  const [failed, setFailed] = useState(false)
  const [reload, setReload] = useState(0)
  const [reading, setReading] = useState<string[]>()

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

  const back = () => {
    setDetails(undefined)
    setIndex(undefined)
    setReading(undefined)
    setReload(n => n + 1)
  }
  if (failed) return (
    <div role="alert" className="space-y-3 py-4 text-sm">
      <p>暂时无法读取口径。请检查网络、数据范围和使用权限，重新选择当前可用的版本。</p>
      <button className="btn btn-sm" type="button" onClick={back}>刷新目录</button>
    </div>
  )
  if (reading ? !details : !index) return <div className="flex items-center gap-2 p-5 text-sm" role="status"><Spinner size={14} />正在核对可用口径…</div>
  if (reading && details) return (
    <>
      <button className="btn btn-xs mb-3" type="button" onClick={back}><ChevronLeft size={13} />返回目录</button>
      <DefinitionComparison items={details} />
    </>
  )
  const needle = query.trim().normalize('NFKC').toLowerCase()
  const shown = (index ?? []).filter(d => [d.name, d.caption, ...d.aliases].some(
    word => word.normalize('NFKC').toLowerCase().includes(needle)))
  return (
    <div className="space-y-3 text-xs">
      <p className="text-dim">在当前可用范围内，选一项查看说明，选两项对比统计规则。查看说明不会查询业务数据。</p>
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex min-w-0 flex-1 basis-48 items-center gap-2 rounded-md border px-2.5 py-1.5">
          <Search size={14} className="shrink-0 text-dim" />
          <input type="search" className="min-w-0 flex-1 bg-transparent outline-none"
                 aria-label="搜索业务口径" placeholder="搜索名称、别名或来源" value={query} onChange={e => setQuery(e.target.value)} />
        </label>
        {selected.length > 0 && <button type="button" className="btn btn-xs" onClick={() => setSelected([])}>清除选择</button>}
        <button type="button" className="btn btn-sm btn-primary" disabled={!selected.length} onClick={() => setReading(selected)}>
          {selected.length === 2 ? '对比两项' : '查看说明'}
        </button>
      </div>
      <div role="status" className="text-dim">找到 {shown.length} 项 · 已选 {selected.length} 项</div>
      <div className="max-h-[49vh] divide-y overflow-y-auto rounded-lg border">
        {!shown.length && <p className="p-4 text-center text-dim">{needle ? '没有匹配的口径，请换个名称或清空搜索。' : '当前范围没有可用的口径，请联系维护者确认授权。'}</p>}
        {shown.map(d => {
          const active = selected.includes(d.ref)
          return (
            <button type="button" key={d.ref} aria-pressed={active} disabled={!active && selected.length === 2}
                    className={clsx('flex w-full items-center gap-3 p-3 text-left hover:bg-soft disabled:opacity-60', active && 'bg-accent-soft')}
                    onClick={() => setSelected(current => active ? current.filter(x => x !== d.ref) : [...current, d.ref])}>
              <span className={clsx('flex size-4 shrink-0 items-center justify-center rounded border', active && 'text-[var(--accent)]')}>
                {active && <Check size={12} aria-hidden />}
              </span>
              <span className="min-w-0 break-words">
                <span className="block font-medium">{d.name}{d.unit && '（' + d.unit + '）'}</span>
                <span className="mt-0.5 block text-dim">{definitionLabel(d)}{d.aliases.length > 0 && ' · 又称' + d.aliases.join('、')}</span>
              </span>
            </button>
          )
        })}
      </div>
    </div>
  )
}

const ALL_SOURCES: string[] = []
export function DefinitionGuide({ sourceIds = ALL_SOURCES, initial = '' }: { sourceIds?: string[]; initial?: string }) {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button type="button" className="btn btn-xs shrink-0" data-definition-guide="" onClick={() => setOpen(true)}>
        <BookOpen size={13} aria-hidden />查口径
      </button>
      <Modal open={open} onClose={() => setOpen(false)} title="查看与对比口径" width={760}>
        {open && <GuideContents key={JSON.stringify(sourceIds)} sourceIds={sourceIds} initial={initial} />}
      </Modal>
    </>
  )
}
