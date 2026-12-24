import { useMemo, useRef, useState, type ReactNode } from 'react'
import { ChevronRight, CornerDownRight, FolderClosed, FolderOpen, GitFork, ListTree, Network, X } from 'lucide-react'
import clsx from 'clsx'

import type { DefinitionRelation } from '../../api/businessDefinitions'
import { buildHierarchy, relationLabel, treeRows, type Branch, type TreeItem } from './metricHierarchy'

type Hierarchy = ReturnType<typeof buildHierarchy>
type Selection = { focus?: string; onFocus: (ref?: string) => void }

function Branches({tree, roots, matches, focus, onFocus}: Selection & {
  tree: Hierarchy; roots: Branch[]; matches: Set<string>
}) {
  const [closed, setClosed] = useState(new Set<string>())
  const rows = treeRows(roots, matches, closed)
  function toggle(key: string) {
    setClosed(before => {
      const next = new Set(before)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }
  return <div className="overflow-y-auto overscroll-contain px-1.5 pb-2" data-tree-branches="">
    {rows.map(({node, depth, expandable}) => {
      const {item, label, key, via} = node
      const open = !closed.has(key)
      const active = item && focus === item.ref
      const hint = item && [via && relationLabel(via), item.hint,
        tree.ambiguous.has(label) && roots === tree.roots && !item.workflow && item.source].filter(Boolean).join(' · ')
      const indent = Math.min(depth, 6) * 13
      const chevron = <ChevronRight size={13} className={clsx('shrink-0 text-dim', open && 'rotate-90')} aria-hidden />
      if (!item) {
        const Icon = open ? FolderOpen : FolderClosed
        return <button key={key} type="button" aria-expanded={open} onClick={() => toggle(key)}
          className="flex w-full items-center gap-1.5 rounded py-2 pr-1 text-left font-medium hover:bg-soft"
          style={{paddingLeft: indent + 4}}>
          {chevron}<Icon size={14} className="shrink-0 text-dim" aria-hidden/>
          <span className="min-w-0 break-words">{label}</span>
        </button>
      }
      return <div key={key} style={{marginLeft: indent}} data-tree-entry={item.ref}
        data-relation={via?.kind ?? 'item'} data-reference={node.reference || undefined}
        className={clsx('flex items-stretch rounded-md', depth > 0 && 'border-l',
          active ? 'bg-accent-soft text-[var(--accent)]' : 'hover:bg-soft')}>
        {expandable ? <button type="button" className="grid w-6 shrink-0 place-items-center rounded hover:bg-hover"
            onClick={() => toggle(key)} aria-label={(open ? '收起' : '展开') + label + '的关系'} aria-expanded={open}>
            {chevron}
          </button> : <span className="flex w-6 shrink-0 items-center justify-center text-faint">
            {node.reference ? <CornerDownRight size={12} aria-hidden/> : <span className="size-1 rounded-full bg-current"/>}
          </span>}
        <button type="button" aria-current={active ? 'true' : undefined} data-tree-pick=""
          className="min-w-0 flex-1 rounded py-1.5 pr-1 text-left" onClick={() => onFocus(item.ref)}
          title={item.name + ' · ' + item.source}>
          <span className="flex flex-wrap items-center gap-x-1 gap-y-0.5">
            <span className={clsx('min-w-0 break-words', active && 'font-semibold',
              !active && !matches.has(item.ref) && 'text-dim')}>{label}</span>
            {tree.shared.has(item.ref) && <span className="inline-flex items-center gap-0.5 rounded border px-1 text-2xs text-[var(--accent)]">
              <GitFork size={10} aria-hidden/>共享
            </span>}
          </span>
          {hint && <span className="mt-0.5 block break-words text-2xs text-dim">
            {hint}
          </span>}
        </button>
      </div>
    })}
  </div>
}

function Relationships({item, tree, onFocus}: Selection & {item: TreeItem; tree: Hierarchy}) {
  const incoming = tree.parents.get(item.ref) ?? []
  const outgoing = tree.children.get(item.ref) ?? []
  const line = (label: string, links: DefinitionRelation[], reverse = false) => links.length > 0 &&
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <span className="text-dim">{label}</span>
      {links.map((link, index) => {
        const target = tree.byRef.get(link.ref)!
        return <button key={index} type="button" onClick={() => onFocus(link.ref)}
          className="min-w-0 break-words text-left text-[var(--accent)] hover:underline">
          {target.name}{tree.ambiguous.has(target.name) && '（' + target.source + '）'} · {relationLabel(link, reverse)}
        </button>
      })}
    </div>
  return <section className="mb-3 space-y-1.5 rounded-lg border bg-panel px-3 py-2.5 text-xs" data-focused-item={item.ref}>
    <div className="flex items-start justify-between gap-2">
      <div className="min-w-0 break-words">
        <strong>{item.name}</strong><span className="ml-2 text-dim">{item.source}</span>
      </div>
      <button type="button" className="btn btn-xs shrink-0" onClick={() => onFocus()}>
        <X size={12} aria-hidden/>返回全部
      </button>
    </div>
    {line('用于计算', incoming.filter(link => link.kind === 'factor'))}
    {line('构成指标', outgoing.filter(link => link.kind === 'factor'))}
    {line('上游驱动', outgoing.filter(link => link.kind === 'upstream_driver'))}
    {line('关联下游', incoming.filter(link => link.kind === 'upstream_driver'), true)}
  </section>
}

/** Navigation filters the existing cards. Shared paths never mount a second editor or trial. */
export function MetricBrowser({items, matches, focus, onFocus, search, children}: Selection & {
  items: TreeItem[]; matches: Set<string>; search: string; children: ReactNode
}) {
  const tree = useMemo(() => buildHierarchy(items), [items])
  const [bySource, setBySource] = useState(false)
  const [open, setOpen] = useState(true)
  const [mobile, setMobile] = useState(false)
  const top = useRef<HTMLDivElement>(null)
  const current = focus && tree.byRef.get(focus)
  const relations = !bySource && tree.roots.length > 0
  function select(ref?: string) {
    onFocus(ref)
    setMobile(false)
    if ((top.current?.getBoundingClientRect().top ?? 0) < 0) top.current?.scrollIntoView({block: 'start'})
  }
  if (!matches.size) return <>{children}</>
  return <div ref={top} className={clsx('grid min-w-0 items-start gap-3', open && 'md:grid-cols-[minmax(14rem,26%)_minmax(0,1fr)]')}>
    <button type="button" className="btn btn-sm justify-self-start md:hidden" aria-expanded={mobile}
      onClick={() => setMobile(prev => !prev)}><ListTree size={14} aria-hidden/>{mobile ? '收起指标树' : '展开指标树'}</button>
    {!open && <button type="button" className="btn btn-sm hidden justify-self-start md:inline-flex" onClick={() => setOpen(true)}>
      <ListTree size={14} aria-hidden/>展开指标树
    </button>}
    <nav aria-label="指标树" data-metric-tree="" className={clsx(
      'max-h-[58dvh] min-w-0 flex-col rounded-lg border bg-panel text-xs md:sticky md:top-2 md:max-h-[calc(100dvh-7rem)]',
      mobile ? 'flex' : 'hidden', open ? 'md:flex' : 'md:hidden')}>
      <div className="flex flex-wrap items-center justify-between gap-1 border-b px-3 py-2">
        <span className="inline-flex items-center gap-1.5 font-semibold"><Network size={13} aria-hidden/>指标树</span>
        <div className="flex items-center gap-1">
          {tree.roots.length ? <select className="rounded border bg-panel px-1 py-1" aria-label="指标树视图"
            value={relations ? 'relations' : 'sources'} onChange={e => setBySource(e.target.value === 'sources')}>
            <option value="relations">按指标关系</option><option value="sources">按来源</option>
          </select> : <span className="text-dim">按来源</span>}
          <button className="hidden rounded p-1 text-dim hover:bg-soft md:block" type="button" onClick={() => setOpen(false)}
            aria-label="收起指标树" title="收起指标树"><X size={13} aria-hidden/></button>
        </div>
      </div>
      <button type="button" className={clsx('mx-1.5 my-1 flex items-center justify-between rounded px-2 py-2 text-left',
        !current ? 'bg-accent-soft font-medium text-[var(--accent)]' : 'hover:bg-soft')} onClick={() => select()}>
        {search ? '全部匹配项' : '全部条目'}<span className="tnum" data-tree-total="">{matches.size}</span>
      </button>
      <Branches key={JSON.stringify([relations, search])} tree={tree} roots={relations ? tree.roots : tree.sources}
        matches={matches} focus={focus} onFocus={select}/>
      {relations && <p className="border-t px-3 py-2 text-2xs leading-relaxed text-dim">
        共享项指向同一口径，只计一次。调整前请核对引用。上游驱动只表示关联。
      </p>}
    </nav>
    <div className="min-w-0" data-tree-content="">
      {current && <Relationships item={current} tree={tree} onFocus={select}/>}
      {children}
    </div>
  </div>
}
