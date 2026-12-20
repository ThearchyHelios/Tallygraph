/**
 * 表格型业务事实输入组件（Wave B3）。
 *
 * 按优先级支持三种录入方式：
 * 1. 从问数结果带入（turn）；
 * 2. 从授权数据源物理表导入并列映射（bound）；
 * 3. 手工表格编辑或粘贴 CSV（user_entered）。
 */
import { useMemo, useState } from 'react'
import { ClipboardPaste, Database, Plus, Sparkles, Trash2 } from 'lucide-react'
import { api } from '../../api/client'
import type {
  ContextTableItem,
  DecisionTableSample,
  FactDef,
  FactSourceKind,
  TableColumnDef,
} from '../../api/decisions'
import { Spinner, toast } from '../../components/ui'

function parseTableRows(raw: string): Array<Record<string, unknown>> {
  const txt = (raw || '').trim()
  if (!txt) return []
  try {
    const parsed = JSON.parse(txt)
    if (Array.isArray(parsed)) {
      return parsed.filter((x): x is Record<string, unknown> => Boolean(x && typeof x === 'object'))
    }
  } catch {
    /* 非合法 JSON 返回空表 */
  }
  return []
}

function coerceCell(raw: string, col: TableColumnDef): unknown {
  const s = raw.trim()
  if (s === '') return col.default ?? ''
  if (col.value_type === 'number') {
    const n = Number(s)
    return Number.isFinite(n) ? n : (col.default ?? 0)
  }
  if (col.value_type === 'integer') {
    const n = Number(s)
    return Number.isFinite(n) ? Math.round(n) : (col.default ?? 0)
  }
  if (col.value_type === 'boolean') {
    return ['1', 'true', 'yes', 'y', '是'].includes(s.toLowerCase())
  }
  if (col.value_type === 'string_list') {
    return s
      .split(/[,，;/|]+/)
      .map((x) => x.trim())
      .filter(Boolean)
  }
  return s
}

function displayCell(val: unknown): string {
  if (val == null) return ''
  if (Array.isArray(val)) return val.join(', ')
  return String(val)
}

function parseCsvLines(text: string): string[][] {
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean)
  return lines.map((line) => {
    const sep = line.includes('\t') ? '\t' : ','
    return line.split(sep).map((cell) => cell.trim().replace(/^"|"$/g, ''))
  })
}

export function TableFactInput({
  fact,
  valueJson,
  sourceKind,
  availableTables = [],
  onChange,
  onImportFromTurn,
  hasTurn,
}: {
  fact: FactDef
  valueJson: string
  sourceKind: FactSourceKind
  availableTables?: ContextTableItem[]
  onChange: (nextJson: string, nextSource: FactSourceKind) => void
  onImportFromTurn?: () => Promise<void>
  hasTurn?: boolean
}) {
  const columns: TableColumnDef[] = useMemo(() => {
    if (fact.columns && fact.columns.length > 0) return fact.columns
    const sample = parseTableRows(valueJson)[0]
    if (!sample) return [{ key: 'id', label: '标识', value_type: 'string' }]
    return Object.keys(sample).map((k) => ({ key: k, label: k, value_type: 'string' as const }))
  }, [fact.columns, valueJson])

  const rows = useMemo(() => parseTableRows(valueJson), [valueJson])

  // 2. 数据表导入抽屉状态
  const [dbOpen, setDbOpen] = useState(false)
  const [selectedTableKey, setSelectedTableKey] = useState('')
  const [sampling, setSampling] = useState(false)
  const [sample, setSample] = useState<DecisionTableSample | null>(null)
  const [colMap, setColMap] = useState<Record<string, string>>({})

  // 3. 粘贴 CSV 抽屉状态
  const [csvOpen, setCsvOpen] = useState(false)
  const [csvText, setCsvText] = useState('')
  const [turnBusy, setTurnBusy] = useState(false)

  const commitRows = (nextRows: Array<Record<string, unknown>>, nextSource: FactSourceKind) => {
    onChange(JSON.stringify(nextRows), nextSource)
  }

  const updateCell = (rowIdx: number, col: TableColumnDef, rawVal: string) => {
    const next = rows.map((r, idx) =>
      idx === rowIdx ? { ...r, [col.key]: coerceCell(rawVal, col) } : r,
    )
    commitRows(next, 'user_entered')
  }

  const addRow = () => {
    const blank: Record<string, unknown> = {}
    for (const c of columns) {
      if (c.default !== undefined && c.default !== null) blank[c.key] = c.default
      else if (c.value_type === 'number' || c.value_type === 'integer') blank[c.key] = 0
      else if (c.value_type === 'string_list') blank[c.key] = []
      else blank[c.key] = ''
    }
    commitRows([...rows, blank], 'user_entered')
  }

  const removeRow = (rowIdx: number) => {
    commitRows(rows.filter((_, idx) => idx !== rowIdx), 'user_entered')
  }

  const handleLoadTableSample = async (tableKey: string) => {
    setSelectedTableKey(tableKey)
    if (!tableKey) {
      setSample(null)
      return
    }
    const [datasource, table] = tableKey.split('::')
    if (!datasource || !table) return
    setSampling(true)
    try {
      const res = await api.decisions.tableSample({ datasource, table, limit: 200 })
      setSample(res)
      const autoMap: Record<string, string> = {}
      for (const col of columns) {
        const exact = res.columns.find((sc) => sc.toLowerCase() === col.key.toLowerCase())
        if (exact) autoMap[col.key] = exact
      }
      setColMap(autoMap)
    } catch (err) {
      toast.error(err)
    } finally {
      setSampling(false)
    }
  }

  const applyTableSample = () => {
    if (!sample || sample.rows.length === 0) {
      toast.info('所选数据表没有可导入的行数据')
      return
    }
    const mapped = sample.rows.map((r) => {
      const item: Record<string, unknown> = {}
      for (const col of columns) {
        const srcCol = colMap[col.key]
        const rawVal = srcCol ? r[srcCol] : undefined
        item[col.key] = rawVal != null ? coerceCell(String(rawVal), col) : (col.default ?? '')
      }
      return item
    })
    commitRows(mapped, 'bound')
    setDbOpen(false)
    toast.ok(`已从数据表「${sample.table}」导入 ${mapped.length} 行实测记录`)
  }

  const applyCsvPaste = () => {
    const parsed = parseCsvLines(csvText)
    if (parsed.length === 0) {
      toast.info('请先粘贴至少一行 CSV 或表格内容')
      return
    }
    const firstRow = parsed[0]
    const hasHeader = firstRow.some((h) =>
      columns.some((c) => c.key.toLowerCase() === h.toLowerCase() || c.label === h),
    )
    const header = hasHeader ? firstRow : columns.map((c) => c.key)
    const dataRows = hasHeader ? parsed.slice(1) : parsed
    const converted = dataRows.map((cells) => {
      const obj: Record<string, unknown> = {}
      columns.forEach((col, cIdx) => {
        const matchIdx = header.findIndex(
          (h) => h.toLowerCase() === col.key.toLowerCase() || h === col.label,
        )
        const raw = cells[matchIdx >= 0 ? matchIdx : cIdx] ?? ''
        obj[col.key] = coerceCell(raw, col)
      })
      return obj
    })
    if (converted.length === 0) {
      toast.info('未解析出有效数据行，请检查粘贴格式')
      return
    }
    commitRows(converted, 'user_entered')
    setCsvOpen(false)
    setCsvText('')
    toast.ok(`已导入 ${converted.length} 行表格数据`)
  }

  return (
    <div className="space-y-2" data-table-fact-input={fact.key} data-fact-source={sourceKind}>
      {/* 三种录入入口（按优先级：问数 > 数据表 > 粘贴 CSV / 手工） */}
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <div className="flex flex-wrap items-center gap-1.5">
          {hasTurn && onImportFromTurn && (
            <button
              type="button"
              className="btn btn-xs btn-primary"
              disabled={turnBusy}
              onClick={async () => {
                setTurnBusy(true)
                try {
                  await onImportFromTurn()
                } finally {
                  setTurnBusy(false)
                }
              }}
              data-table-import-turn=""
            >
              {turnBusy ? <Spinner size={11} /> : <Sparkles size={11} aria-hidden />} 从问数结果带入
            </button>
          )}
          <button
            type="button"
            className="btn btn-xs"
            onClick={() => {
              setDbOpen((v) => !v)
              setCsvOpen(false)
            }}
            data-table-import-db=""
          >
            <Database size={11} aria-hidden /> 从数据表导入
          </button>
          <button
            type="button"
            className="btn btn-xs"
            onClick={() => {
              setCsvOpen((v) => !v)
              setDbOpen(false)
            }}
            data-table-import-csv=""
          >
            <ClipboardPaste size={11} aria-hidden /> 粘贴 CSV
          </button>
          <button type="button" className="btn btn-xs btn-ghost" onClick={addRow} data-table-add-row="">
            <Plus size={11} aria-hidden /> 添加行
          </button>
        </div>
        <span className="tnum text-2xs text-faint">共 {rows.length} 行</span>
      </div>

      {/* 数据表导入面板 */}
      {dbOpen && (
        <div className="rounded-md border bg-elev p-2.5 space-y-2 text-2xs" data-table-db-picker="">
          <div className="flex flex-wrap items-center gap-2">
            <select
              className="field flex-1 text-xs"
              value={selectedTableKey}
              onChange={(e) => void handleLoadTableSample(e.target.value)}
            >
              <option value="">请选择已授权数据表…</option>
              {availableTables.map((t) => (
                <option key={`${t.datasource}::${t.table}`} value={`${t.datasource}::${t.table}`}>
                  {t.datasource} / {t.table}
                  {t.label && t.label !== t.table ? `（${t.label}）` : ''}
                </option>
              ))}
            </select>
            {sampling && <Spinner size={12} />}
          </div>
          {availableTables.length === 0 && (
            <div className="text-faint">当前工作区尚无已接入的数据表，可先在「数据」页接入数据源，或使用粘贴 CSV / 手工录入。</div>
          )}
          {sample && (
            <div className="space-y-2">
              <div className="text-dim">
                已读取 {sample.sampled_rows} 行，请核对列映射关系：
              </div>
              <div className="grid gap-1.5 sm:grid-cols-2 lg:grid-cols-3">
                {columns.map((col) => (
                  <label key={col.key} className="space-y-0.5">
                    <span className="font-medium text-fg">{col.label}</span>
                    <select
                      className="field w-full py-0.5 text-2xs"
                      value={colMap[col.key] ?? ''}
                      onChange={(e) => setColMap((prev) => ({ ...prev, [col.key]: e.target.value }))}
                    >
                      <option value="">— 忽略 / 默认值 —</option>
                      {sample.columns.map((sc) => (
                        <option key={sc} value={sc}>{sc}</option>
                      ))}
                    </select>
                  </label>
                ))}
              </div>
              <div className="flex justify-end gap-1.5">
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setDbOpen(false)}>
                  取消
                </button>
                <button type="button" className="btn btn-xs btn-primary" onClick={applyTableSample}>
                  确认导入 {sample.rows.length} 行
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* 粘贴 CSV 面板 */}
      {csvOpen && (
        <div className="rounded-md border bg-elev p-2.5 space-y-2 text-2xs" data-table-csv-box="">
          <div className="text-dim">
            支持从表格软件直接复制或粘贴逗号/制表符分隔内容（列序：{columns.map((c) => c.label).join('、')}）：
          </div>
          <textarea
            rows={4}
            className="field mono w-full text-2xs"
            placeholder={`${columns.map((c) => c.key).join(',')}\nWO-01,4,12,2,A,LINE-A;LINE-B`}
            value={csvText}
            onChange={(e) => setCsvText(e.target.value)}
            data-table-csv-textarea=""
          />
          <div className="flex justify-end gap-1.5">
            <button type="button" className="btn btn-xs btn-ghost" onClick={() => setCsvOpen(false)}>
              取消
            </button>
            <button type="button" className="btn btn-xs btn-primary" onClick={applyCsvPaste} data-table-csv-apply="">
              解析并替换表格
            </button>
          </div>
        </div>
      )}

      {/* 可编辑表格 */}
      <div className="max-h-64 overflow-auto rounded border bg-panel">
        <table className="w-full text-left text-2xs">
          <thead className="sticky top-0 border-b bg-elev text-dim">
            <tr>
              {columns.map((c) => (
                <th key={c.key} className="px-2 py-1.5 font-medium whitespace-nowrap">
                  {c.label}
                  {c.unit ? <span className="ml-0.5 text-faint">({c.unit})</span> : null}
                </th>
              ))}
              <th className="w-8 px-1.5 py-1.5" aria-label="删除行" />
            </tr>
          </thead>
          <tbody className="divide-y">
            {rows.length === 0 ? (
              <tr>
                <td colSpan={columns.length + 1} className="px-3 py-4 text-center text-faint">
                  暂无记录，请点击上方按钮导入或添加行。
                </td>
              </tr>
            ) : (
              rows.map((row, rIdx) => (
                <tr key={rIdx} data-table-row={rIdx}>
                  {columns.map((col) => (
                    <td key={col.key} className="px-1.5 py-1">
                      <input
                        type={col.value_type === 'number' || col.value_type === 'integer' ? 'number' : 'text'}
                        step="any"
                        className="field w-full py-0.5 text-2xs"
                        value={displayCell(row[col.key])}
                        onChange={(e) => updateCell(rIdx, col, e.target.value)}
                        aria-label={`${col.label} 第 ${rIdx + 1} 行`}
                      />
                    </td>
                  ))}
                  <td className="px-1 py-1 text-center">
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost text-faint hover:text-[var(--st-failed)]"
                      onClick={() => removeRow(rIdx)}
                      aria-label={`删除第 ${rIdx + 1} 行`}
                    >
                      <Trash2 size={11} aria-hidden />
                    </button>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
