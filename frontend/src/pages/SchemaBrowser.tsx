import { useEffect, useMemo, useState } from 'react'
import { ChevronRight, KeyRound, Search } from 'lucide-react'
import clsx from 'clsx'
import { api } from '../api/client'
import type { TableSchema } from '../api/client'
import { ErrorState, Skeleton } from '../components/ui'
import { formatNumber } from '../lib/format'
import type { DataSource } from '../types'

type SchemaBrowserProps = {
  row: Pick<DataSource, 'id' | 'origin' | 'table_count' | 'schema_synced_at'> & {
    current_snapshot?: { id: string } | null
  }
  expandFirst?: boolean
}

/** 一次最多画这么多行：上千个对象的库全画出来会卡，过滤一下就够用了 */
const SCHEMA_ROWS = 300

type ColumnsState = TableSchema | { error: unknown } | 'loading'

/**
 * 结构浏览器：助手写 SQL 靠的就是这份结构，用户得能方便地核对「它看到了
 * 什么」。按 schema 分组，一行一张表，点开懒加载列（名称 / 类型 / 说明）。
 *
 * 列信息取后端给的结构化字段（columns / kind / comment / found）。以前解析给
 * 模型看的那段 detail 文本，列注释里带两个空格或换行就会错位
 */
export function SchemaBrowser(props: SchemaBrowserProps) {
  // 换源时清空展开和过滤状态，同源刷新则保留滚动位置和仍然存在的展开项。
  return <SchemaTables key={props.row.id} {...props} />
}

function SchemaTables({ row, expandFirst = false }: SchemaBrowserProps) {
  const [schema, setSchema] = useState<{ tables: string[]; details: Map<string, ColumnsState> } | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [q, setQ] = useState('')
  const [expanded, setExpanded] = useState<Set<string> | null>(null)
  const tables = schema?.tables

  useEffect(() => {
    let live = true
    api.datasources.schema(row.id).then(
      (s) => {
        if (!live) return
        const names: string[] = [...(s.tables ?? [])]
        setSchema({ tables: names, details: new Map() })
        setError(null)
        setExpanded((previous) => previous
          ? new Set(names.filter((name) => previous.has(name)))
          : new Set(expandFirst ? names.slice(0, 1) : []))
        if (names.length <= 8) setQ('')
      },
      (e) => { if (live) setError(e) },
    )
    return () => { live = false }
  }, [row.id, row.schema_synced_at, row.table_count, row.current_snapshot?.id, expandFirst])

  useEffect(() => {
    if (!expanded || !schema) return
    // 每次刷新都会生成新的表清单。旧列请求即使最后返回，也不能写入新清单的缓存。
    const save = (table: string, value: ColumnsState) => setSchema((current) =>
      current?.tables === schema.tables
        ? { tables: current.tables, details: new Map(current.details).set(table, value) }
        : current)
    for (const t of expanded) {
      if (schema.details.has(t)) continue
      save(t, 'loading')
      api.datasources.tableSchema(row.id, t).then(
        (s) => save(t, s),
        (error) => save(t, { error }),
      )
    }
  }, [expanded, schema, row.id])

  const filtered = useMemo(() => {
    const needle = q.trim().toLowerCase()
    return (tables ?? []).filter((t) => !needle || t.toLowerCase().includes(needle))
  }, [tables, q])
  const groups = useMemo(() => {
    const m = new Map<string, string[]>()
    for (const t of filtered.slice(0, SCHEMA_ROWS)) {
      const i = t.lastIndexOf('.')
      const g = i > 0 ? t.slice(0, i) : ''
      m.set(g, [...(m.get(g) ?? []), t])
    }
    return [...m.entries()]
  }, [filtered])

  const toggle = (t: string) => setExpanded((s) => {
    const next = new Set(s ?? [])
    if (next.has(t)) next.delete(t)
    else next.add(t)
    return next
  })

  if (error) return <div className="border-t p-3"><ErrorState compact error={error} /></div>
  if (!schema || !tables) return <div className="border-t p-3"><Skeleton rows={4} height={10} gap={8} /></div>

  return (
    <div className="border-t" data-schema-browser>
      {tables.length > 8 && (
        <div className="flex items-center gap-2 border-b px-3 py-1.5">
          <Search size={12} className="text-faint" aria-hidden />
          <input
            className="min-w-0 flex-1 bg-transparent text-xs outline-none placeholder:text-faint"
            placeholder={`在 ${tables.length} 个对象中查找…`}
            aria-label="过滤表名"
            value={q}
            onChange={(e) => setQ(e.target.value)}
          />
          {q && <span className="tnum text-2xs text-faint">{filtered.length} 个匹配</span>}
        </div>
      )}
      {/* 不留上内边距：sticky 的分组头贴着滚动区的内边距停，留了就会有一条缝，下面的行从缝里漏出来 */}
      <div className="max-h-[420px] overflow-y-auto px-2 pb-1.5">
        {!filtered.length && <div className="px-1 py-2 text-xs text-faint">没有匹配「{q}」的对象</div>}
        {groups.map(([group, list]) => (
          <div key={group || '_'} className="mb-1">
            {(groups.length > 1 || group) && (
              <div className="sticky top-0 z-[1] -mx-2 flex items-center gap-1.5 border-b border-[var(--hairline)] bg-panel px-3 py-1 text-2xs font-medium text-faint">
                {group || '默认 schema'} <span className="tnum opacity-70">{list.length}</span>
              </div>
            )}
            {list.map((t) => {
              const isOpen = expanded?.has(t) ?? false
              const d = schema.details.get(t)
              const loaded = d && typeof d === 'object' && 'table' in d ? d : null
              return (
                <div key={t}>
                  <button
                    type="button"
                    className="flex w-full items-center gap-1.5 rounded px-1 py-[3px] text-left hover:bg-hover"
                    aria-expanded={isOpen}
                    onClick={() => toggle(t)}
                  >
                    <ChevronRight size={11} className={clsx('shrink-0 text-faint transition-transform', isOpen && 'rotate-90')} aria-hidden />
                    <span className="mono truncate text-xs">{group ? t.slice(group.length + 1) : t}</span>
                    {loaded?.kind === 'view' && <span className="text-2xs text-faint">视图</span>}
                    {!!loaded?.columns?.length && (
                      <span className="tnum text-2xs text-faint">{loaded.columns.length} 列</span>
                    )}
                  </button>
                  {isOpen && <ColumnList detail={d} uploaded={row.origin === 'upload'} />}
                </div>
              )
            })}
          </div>
        ))}
        {filtered.length > SCHEMA_ROWS && (
          <div className="px-1 py-1.5 text-2xs text-faint">
            另有 {formatNumber(filtered.length - SCHEMA_ROWS)} 个未列出，请输入关键字缩小范围
          </div>
        )}
      </div>
    </div>
  )
}

function ColumnList({ detail, uploaded }: { detail?: ColumnsState; uploaded: boolean }) {
  if (!detail || detail === 'loading') {
    return <div className="mb-1 ml-5 py-1"><Skeleton rows={3} height={9} gap={6} /></div>
  }
  if ('error' in detail) return <div className="mb-1.5 ml-5"><ErrorState compact error={detail.error} /></div>
  if (detail.found === false) {
    // 清单里有、缓存里却找不到：清单和列是两次请求取的，中间重新探查过。
    // 只认明确的 false：老后端的响应里根本没有 found，得往下走到原文显示
    return (
      <div className="mb-1.5 ml-5 text-2xs text-faint">
        {uploaded
          // 上传的表格没有「探查结构」：结构跟着版本走，清单和列之间多半是换了版本
          ? '当前版本中已没有这张表，可能刚重新上传过。请收起后再展开。'
          : '缓存中已没有这张表的结构，可能刚重新探查过。请收起后再展开，或点击「探查结构」。'}
      </div>
    )
  }
  // 老后端只给 detail 文本：原样显示，不去解析
  if (!detail.columns) {
    return <div className="mono mb-1.5 ml-5 whitespace-pre-wrap text-2xs text-dim">{detail.detail || '没有列信息'}</div>
  }
  const view = detail.kind === 'view'
  return (
    <div className="mb-1.5 ml-5 mt-0.5 overflow-hidden rounded-md border bg-bg">
      {(detail.comment || view) && (
        <div className="flex gap-2 border-b px-2 py-1 text-2xs text-dim">
          {view && <span className="chip">视图</span>}
          {detail.comment && <span className="whitespace-pre-line">{detail.comment}</span>}
        </div>
      )}
      {!detail.columns.length ? (
        <div className="px-2 py-1.5 text-2xs text-faint">探查时未获取到列信息</div>
      ) : (
        <table className="w-full text-2xs">
          <thead className="text-faint">
            <tr className="border-b">
              <th className="w-[38%] px-2 py-1 text-left font-medium">列</th>
              <th className="w-[24%] px-2 py-1 text-left font-medium">类型</th>
              <th className="px-2 py-1 text-left font-medium">说明</th>
            </tr>
          </thead>
          <tbody>
            {detail.columns.map((c) => (
              <tr key={c.name} className="border-b border-[var(--hairline)] last:border-0">
                <td className="mono px-2 py-[3px]">
                  {c.pk && <KeyRound size={9} className="mr-1 inline text-[var(--accent)]" aria-label="主键" />}
                  {c.name}
                </td>
                <td className="mono px-2 py-[3px] text-faint">{c.type}</td>
                <td className="px-2 py-[3px] text-dim">
                  {c.not_null && <span className="mr-1.5 text-faint">非空</span>}
                  {c.comment && <span className="whitespace-pre-line">{c.comment}</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}
