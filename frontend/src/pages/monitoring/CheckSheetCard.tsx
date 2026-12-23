import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertTriangle,
  ClipboardCheck,
  ExternalLink,
  FileSearch,
  Layers,
  Play,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type {
  BatchCheckSheetResult,
  CheckSheetPeriodRow,
  DiagnosisCheckSheet,
  MetricMonitoringContext,
  SemanticMetricSummary,
} from '../../api/monitoring'
import { toast } from '../../components/ui'

const SHEET_STATUS_META: Record<
  DiagnosisCheckSheet['status'],
  { label: string; color: string; bg: string }
> = {
  verified: {
    label: '独立核对通过',
    color: 'var(--ok)',
    bg: 'color-mix(in srgb, var(--ok) 14%, transparent)',
  },
  observation_only: {
    label: '仅供观察，尚未独立核验',
    color: 'var(--warn)',
    bg: 'color-mix(in srgb, var(--warn) 14%, transparent)',
  },
  blocked_failed: {
    label: '核对失败 · 已阻断归因',
    color: 'var(--err)',
    bg: 'color-mix(in srgb, var(--err) 14%, transparent)',
  },
  insufficient_data: {
    label: '数据不足 · 已阻断归因',
    color: 'var(--err)',
    bg: 'color-mix(in srgb, var(--err) 14%, transparent)',
  },
}

const PERIOD_STATUS_LABEL: Record<CheckSheetPeriodRow['status'], { label: string; color: string }> = {
  verified: { label: '核对通过', color: 'var(--ok)' },
  observation_only: { label: '观测级（无独立参照）', color: 'var(--warn)' },
  failed: { label: '超差 / 口径失败', color: 'var(--err)' },
  missing_data: { label: '数据缺失', color: 'var(--err)' },
  zero_denominator: { label: '零分母（不可算比率）', color: 'var(--err)' },
  blocked: { label: '已阻断', color: 'var(--err)' },
}

function fmtNum(v: number | null | undefined, unit = ''): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v.toFixed(2)}${unit}`
}

function fmtDiff(v: number | null | undefined, deltaUnit = ''): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(2)}${deltaUnit ? ` ${deltaUnit}` : ''}`
}

export function CheckSheetCard({
  checkSheet,
  onOpenEvidence,
}: {
  checkSheet: DiagnosisCheckSheet
  onOpenEvidence?: () => void
}) {
  const meta = SHEET_STATUS_META[checkSheet.status] ?? SHEET_STATUS_META.observation_only

  return (
    <section
      data-testid="check-sheet-card"
      className="rounded-xl border bg-panel p-5 flex flex-col gap-3.5 text-xs"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <ClipboardCheck size={16} className="text-accent" />
            <h2 className="text-sm font-semibold text-fg">指标自行核对检查单</h2>
            <span
              className="inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-semibold"
              style={{ background: meta.bg, color: meta.color }}
            >
              {checkSheet.status === 'verified' ? (
                <ShieldCheck size={12} />
              ) : (
                <ShieldAlert size={12} />
              )}
              {meta.label}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-2xs text-dim">
            <span>
              单位：<b className="text-fg">{checkSheet.unit || '原值'}</b>
            </span>
            <span>
              舍入：<b className="text-fg">{checkSheet.rounding.label}</b>
            </span>
            <span>
              容差：<b className="mono text-fg">{checkSheet.tolerance_label}</b>
            </span>
            <span>
              外部参考：
              <b className="text-fg">
                {checkSheet.external_reference_provided
                  ? checkSheet.external_reference_source || '已填写'
                  : '未提供'}
              </b>
            </span>
          </div>
        </div>
        {onOpenEvidence && (
          <button type="button" className="btn btn-xs" onClick={onOpenEvidence}>
            <FileSearch size={12} />
            核查原始核算证据
          </button>
        )}
      </div>

      {/* Observation-Only Boundary Banner */}
      {checkSheet.observation_boundary_note && (
        <div
          className="rounded-lg border px-3.5 py-2.5 text-2xs leading-relaxed"
          style={{
            borderColor: checkSheet.observation_only
              ? 'color-mix(in srgb, var(--warn) 45%, var(--border))'
              : 'color-mix(in srgb, var(--accent) 30%, var(--border))',
            background: checkSheet.observation_only
              ? 'color-mix(in srgb, var(--warn) 9%, var(--bg-panel))'
              : 'color-mix(in srgb, var(--accent) 5%, var(--bg-panel))',
          }}
        >
          <span
            className="font-semibold"
            style={{ color: checkSheet.observation_only ? 'var(--warn)' : 'var(--accent)' }}
          >
            {checkSheet.observation_only ? '使用限制 · ' : '核对依据 · '}
          </span>
          <span className="text-fg">{checkSheet.observation_boundary_note
            .replace(/^观测级分析边界：/, '').replace('（observation_only）', '')}</span>
        </div>
      )}

      {/* Base vs Target Comparison Table */}
      <div className="overflow-x-auto">
        <table className="w-full border-collapse text-left text-xs tnum">
          <thead>
            <tr className="border-b text-2xs text-dim">
              <th className="py-2 pr-3 font-medium">对比期次</th>
              <th className="py-2 pr-3 font-medium">主指标值</th>
              <th className="py-2 pr-3 font-medium">外部参考值</th>
              <th className="py-2 pr-3 font-medium">独立复算</th>
              <th className="py-2 pr-3 font-medium">与参考差值</th>
              <th className="py-2 pr-3 font-medium">与复算差值</th>
              <th className="py-2 font-medium">核对结论与失败原因</th>
            </tr>
          </thead>
          <tbody className="divide-y">
            {checkSheet.periods.map((row) => {
              const st = PERIOD_STATUS_LABEL[row.status] ?? { label: row.status, color: 'var(--text-dim)' }
              const hasNumDen = row.numerator != null && row.denominator != null
              return (
                <tr key={`${row.role}-${row.period}`}>
                  <td className="py-2.5 pr-3 whitespace-nowrap">
                    <span className="rounded bg-elev px-1.5 py-0.5 text-[10px] text-dim mr-1.5">
                      {row.role === 'base' ? '基期' : '本期'}
                    </span>
                    <span className="mono font-medium text-fg">{row.period}</span>
                    {row.calendar_tag && (
                      <span className="ml-1.5 rounded border px-1.5 py-0.5 text-[10px] text-[var(--warn)]">
                        {row.calendar_tag}
                      </span>
                    )}
                  </td>
                  <td className="py-2.5 pr-3 font-semibold text-fg">
                    {fmtNum(row.primary_value, checkSheet.unit)}
                  </td>
                  <td className="py-2.5 pr-3 text-accent">
                    {row.external_reference != null ? fmtNum(row.external_reference, checkSheet.unit) : '未提供'}
                  </td>
                  <td className="py-2.5 pr-3">
                    <div className="font-medium text-fg">
                      {row.independent_value != null ? fmtNum(row.independent_value, checkSheet.unit) : '未配置独立复算'}
                    </div>
                    {hasNumDen && (
                      <div className="text-[10px] text-dim mono">
                        分子 {row.numerator ?? '—'}
                        {row.deduction != null && row.deduction !== 0 ? ` (扣减 ${row.deduction})` : ''} / 分母{' '}
                        {row.denominator ?? '—'}
                        {row.row_count != null ? ` · ${row.row_count}行` : ''}
                      </div>
                    )}
                  </td>
                  <td
                    className="py-2.5 pr-3 mono"
                    style={{
                      color:
                        row.diff_vs_reference == null
                          ? 'var(--text-dim)'
                          : Math.abs(row.diff_vs_reference) <= checkSheet.tolerance
                            ? 'var(--ok)'
                            : 'var(--err)',
                    }}
                  >
                    {fmtDiff(row.diff_vs_reference, checkSheet.delta_unit)}
                  </td>
                  <td
                    className="py-2.5 pr-3 mono"
                    style={{
                      color:
                        row.diff_vs_independent == null
                          ? 'var(--text-dim)'
                          : Math.abs(row.diff_vs_independent) <= checkSheet.tolerance
                            ? 'var(--ok)'
                            : 'var(--err)',
                    }}
                  >
                    {fmtDiff(row.diff_vs_independent, checkSheet.delta_unit)}
                  </td>
                  <td className="py-2.5">
                    <span className="font-semibold" style={{ color: st.color }}>
                      {st.label}
                    </span>
                    {row.failure_reasons.length > 0 && (
                      <div className="mt-0.5 max-w-sm text-[11px] text-[var(--err)]">
                        {row.failure_reasons.join('；')}
                      </div>
                    )}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>

      {/* Explicit Failure Reasons & Actionable Remediation */}
      {checkSheet.failure_reasons.length > 0 && (
        <div
          className="rounded-lg border p-3.5 space-y-2 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--err) 45%, var(--border))',
            background: 'color-mix(in srgb, var(--err) 7%, var(--bg-panel))',
          }}
        >
          <div className="flex items-center gap-1.5 font-semibold text-[var(--err)]">
            <AlertTriangle size={14} />
            <span>检查阻断原因（共 {checkSheet.failure_reasons.length} 项 · 已停止输出量化归因）</span>
          </div>
          <ul className="space-y-1.5">
            {checkSheet.failure_reasons.map((fr, i) => (
              <li key={i} className="rounded border bg-panel px-3 py-2 space-y-0.5">
                <div className="font-medium text-fg">
                  [{fr.code}]{fr.period ? ` (${fr.period})` : ''} {fr.message}
                </div>
                <div className="text-accent">下一步建议：{fr.next_action}</div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}

const STRICT_NUM_RE = /^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$/
const PERIOD_TOKEN_RE = /^\d{4}-\d{2}(?:-\d{2})?$|^\d{4}-W\d{2}$/i

export type ParsedNumResult =
  | { kind: 'empty' }
  | { kind: 'ok'; value: number }
  | { kind: 'invalid'; error: string }

/** Strictly distinguish unprovided (empty), valid zero/number (including `%` on percent metrics & NFKC full-width), and invalid text. */
export function parseReferenceInput(raw: string, unit: string, label = '外部参考值'): ParsedNumResult {
  const norm = raw.normalize('NFKC').trim()
  if (norm === '') return { kind: 'empty' }
  let clean = norm.replace(/,/g, '').replace(/\s+/g, '')
  const isPctMetric = (unit || '').includes('%')
  if (clean.endsWith('%')) {
    if (!isPctMetric) {
      return {
        kind: 'invalid',
        error: `${label}包含百分号「${raw.trim()}」，但当前指标单位为「${unit || '无单位'}」，请填写纯数字。`,
      }
    }
    clean = clean.slice(0, -1).trim()
    if (clean.endsWith('%')) {
      return {
        kind: 'invalid',
        error: `${label}「${raw.trim()}」包含重复百分号，请填写如 95 或 95%。`,
      }
    }
  }
  if (!STRICT_NUM_RE.test(clean)) {
    return {
      kind: 'invalid',
      error: `${label}「${raw.trim()}」无法解析为有效数字${isPctMetric ? '（百分比指标支持如 95 或 95%）' : ''}。`,
    }
  }
  const num = Number(clean)
  if (!Number.isFinite(num)) {
    return { kind: 'invalid', error: `${label}「${raw.trim()}」超出有效数值范围。` }
  }
  return { kind: 'ok', value: num }
}

/** Strictly parse tolerance so empty uses fallback, valid `0` stays exact `0`, and invalid strings are rejected before submit. */
export function parseToleranceInput(raw: string, fallback = 0.05): { kind: 'ok'; value: number } | { kind: 'invalid'; error: string } {
  const norm = raw.normalize('NFKC').trim()
  if (norm === '') return { kind: 'ok', value: fallback }
  const clean = norm.replace(/,/g, '').replace(/\s+/g, '')
  if (!STRICT_NUM_RE.test(clean)) {
    return { kind: 'invalid', error: `容差「${raw.trim()}」格式无效，请输入 0 ~ 100 的数字（0 表示严格零容差）。` }
  }
  const num = Number(clean)
  if (!Number.isFinite(num) || num < 0 || num > 100) {
    return { kind: 'invalid', error: `容差须在 0 到 100 之间（当前：${raw.trim()}）。` }
  }
  return { kind: 'ok', value: num }
}

const AUTO_SPLIT_SENTINEL = '__auto__'

export function BatchCheckSheetPanel({
  enabledMetrics,
  metricKey,
  onMetricChange,
  metricContext,
}: {
  enabledMetrics: SemanticMetricSummary[]
  metricKey: string
  onMetricChange: (mk: string) => void
  metricContext: MetricMonitoringContext | null
}) {
  const [splitDim, setSplitDim] = useState<string>(AUTO_SPLIT_SENTINEL)
  const [pairsText, setPairsText] = useState<string | null>(null)
  const [tolerance, setTolerance] = useState('0.05')
  const [formError, setFormError] = useState<string | null>(null)
  const [mode, setMode] = useState<'check' | 'diagnose'>('check')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<BatchCheckSheetResult | null>(null)
  const [localCtx, setLocalCtx] = useState<MetricMonitoringContext | null>(metricContext)

  useEffect(() => {
    if (metricContext && metricContext.metric_key === metricKey) {
      setLocalCtx(metricContext)
      return
    }
    if (!metricKey) {
      setLocalCtx(null)
      return
    }
    let alive = true
    void monitoringApi
      .getMetricContext(metricKey)
      .then((c) => {
        if (alive) setLocalCtx(c)
      })
      .catch(() => {
        if (alive) setLocalCtx(null)
      })
    return () => {
      alive = false
    }
  }, [metricKey, metricContext])

  useEffect(() => {
    setSplitDim(AUTO_SPLIT_SENTINEL)
    setFormError(null)
    setResult(null)
  }, [metricKey])

  const dims = localCtx?.dimensions ?? []
  const autoSplitDim = dims.find((d) => d.entity_key)?.key ?? dims[dims.length - 1]?.key ?? ''
  const selectedSelectValue = splitDim === AUTO_SPLIT_SENTINEL ? autoSplitDim : splitDim
  const effectiveSplitDim = selectedSelectValue

  const suggestedPairs = (() => {
    const bp = localCtx?.date_range.suggested_base_period
    const tp = localCtx?.date_range.suggested_target_period
    if (bp && tp) return `${bp} -> ${tp}`
    return ''
  })()

  const effectivePairsText = pairsText ?? suggestedPairs
  const selected = enabledMetrics.find(m => m.key === metricKey)
  const periodFormat = selected?.default_time_grain === 'month' ? 'YYYY-MM' : 'YYYY-MM-DD'
  const pairExample = periodFormat + ' -> ' + periodFormat

  const handleRunBatch = async () => {
    setFormError(null)
    if (!metricKey) {
      toast.warn('请先选择语义指标')
      return
    }
    const tolParsed = parseToleranceInput(tolerance, 0.05)
    if (tolParsed.kind === 'invalid') {
      setFormError(tolParsed.error)
      toast.warn(tolParsed.error)
      return
    }
    const parsedPairs: Array<{ base_period: string; target_period: string }> = []
    const badLines: string[] = []
    const rawLines = effectivePairsText.split('\n')
    rawLines.forEach((rawLine, idx) => {
      const line = rawLine.normalize('NFKC').trim()
      if (!line) return
      const parts = line.split(/\s*(?:->|→|,|，)\s*/).filter(Boolean)
      if (parts.length !== 2 || !PERIOD_TOKEN_RE.test(parts[0]) || !PERIOD_TOKEN_RE.test(parts[1])) {
        badLines.push(`第 ${idx + 1} 行「${rawLine.trim()}」`)
        return
      }
      parsedPairs.push({ base_period: parts[0], target_period: parts[1] })
    })
    if (badLines.length > 0) {
      const msg = `对比期格式无法解析。${badLines.slice(0, 3).join('、')}（每行须为「${pairExample}」）。`
      setFormError(msg)
      toast.warn(msg)
      return
    }
    if (parsedPairs.length === 0) {
      const msg = '请至少填写一组对比期（' + pairExample + '）'
      setFormError(msg)
      toast.warn(msg)
      return
    }
    setBusy(true)
    try {
      const res = await monitoringApi.runBatchCheckSheet({
        metric_key: metricKey,
        monitoring_target: effectiveSplitDim
          ? { mode: 'per_object', split_by: [effectiveSplitDim], include_parent_dims: true }
          : { mode: 'overall', split_by: [] },
        period_pairs: parsedPairs,
        mode,
        tolerance_pp: tolParsed.value,
      })
      setResult(res)
      const failedCnt = res.summary.failed ?? (res.summary.blocked_failed + res.summary.insufficient_data)
      toast.ok(
        `批量检查单已完成：请求 ${res.summary.requested ?? res.summary.total} 项，完成 ${res.summary.completed ?? res.summary.total} 项（通过 ${res.summary.verified}，失败/阻断 ${failedCnt}，未处理 ${res.summary.unprocessed ?? 0}）`,
      )
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-col gap-4 text-xs">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label className="mb-1 block text-2xs text-dim">目标业务指标</label>
          <select
            className="field"
            value={metricKey}
            onChange={(e) => {
              onMetricChange(e.target.value)
              setSplitDim(AUTO_SPLIT_SENTINEL)
              setFormError(null)
              setResult(null)
            }}
          >
            {enabledMetrics.map((m) => (
              <option key={m.key} value={m.key}>
                {m.name} ({m.key})
              </option>
            ))}
          </select>
        </div>
        <div>
          <label className="mb-1 block text-2xs text-dim">逐对象拆分维度</label>
          <select
            data-testid="batch-split-dim-select"
            className="field"
            value={selectedSelectValue}
            onChange={(e) => setSplitDim(e.target.value)}
          >
            <option value="">全量汇总（不拆对象）</option>
            {dims.map((d) => (
              <option key={d.key} value={d.key}>
                {d.label} ({d.key} · {d.value_count} 个对象)
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <div className="sm:col-span-2">
          <label className="mb-1 block text-2xs text-dim">
            多期对比列表（每行一组「基期 -&gt; 本期」{selected?.default_time_grain === 'week' && '，填写每周周一的日期'}）
          </label>
          <textarea
            data-testid="batch-period-pairs-input"
            className="field mono min-h-[72px] text-xs"
            value={effectivePairsText}
            onChange={(e) => setPairsText(e.target.value)}
            placeholder={pairExample}
          />
        </div>
        <div className="flex flex-col gap-2">
          <div>
            <label className="mb-1 block text-2xs text-dim">核对容差（{selected?.unit?.includes('%') ? '个百分点' : selected?.unit || '指标单位'}）</label>
            <input
              className="field mono"
              value={tolerance}
              onChange={(e) => setTolerance(e.target.value)}
            />
          </div>
          <div>
            <label className="mb-1 block text-2xs text-dim">批量执行模式</label>
            <select
              className="field"
              value={mode}
              onChange={(e) => setMode(e.target.value as typeof mode)}
            >
              <option value="check">快速核对检查（独立复算）</option>
              <option value="diagnose">核对并自动归因（L0→L3）</option>
            </select>
          </div>
        </div>
      </div>

      {formError && (
        <div
          data-testid="batch-form-error"
          className="rounded-lg border px-3 py-2 text-2xs text-[var(--err)]"
          style={{
            borderColor: 'color-mix(in srgb, var(--err) 40%, var(--border))',
            background: 'color-mix(in srgb, var(--err) 8%, transparent)',
          }}
        >
          {formError}
        </div>
      )}

      <div className="flex justify-end">
        <button
          type="button"
          data-testid="run-batch-check-btn"
          className="btn btn-primary btn-sm"
          disabled={busy}
          onClick={() => void handleRunBatch()}
        >
          <Layers size={13} />
          {busy ? '正在核对多个对象和周期…' : '执行多对象多期检查单'}
        </button>
      </div>

      {result && (
        <div className="rounded-xl border bg-elev/30 p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold text-fg">
              批量核对结果：{result.metric_name}（请求 {result.summary.requested ?? result.summary.total} · 完成 {result.summary.completed ?? result.summary.total} · 未处理 {result.summary.unprocessed ?? 0}）
            </span>
            <div className="flex flex-wrap gap-2 text-2xs tnum">
              <span className="rounded bg-panel border px-2 py-0.5 text-[var(--ok)]">
                核对通过：{result.summary.verified}
              </span>
              <span className="rounded bg-panel border px-2 py-0.5 text-[var(--warn)]">
                观测级：{result.summary.observation_only}
              </span>
              <span className="rounded bg-panel border px-2 py-0.5 text-[var(--err)]">
                失败/阻断：{result.summary.failed ?? (result.summary.blocked_failed + result.summary.insufficient_data)}
              </span>
              <span className="rounded bg-panel border px-2 py-0.5 text-dim">
                容差：±{result.tolerance}
              </span>
            </div>
          </div>
          {(result.warnings?.length ?? 0) > 0 && (
            <div className="rounded border px-3 py-1.5 text-[11px] text-[var(--warn)] bg-panel">
              {result.warnings!.join('；')}
            </div>
          )}

          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-xs tnum">
              <thead>
                <tr className="border-b text-2xs text-dim">
                  <th className="py-1.5 pr-3">业务对象</th>
                  <th className="py-1.5 pr-3">基期 → 本期</th>
                  <th className="py-1.5 pr-3">基期主值</th>
                  <th className="py-1.5 pr-3">本期主值</th>
                  <th className="py-1.5 pr-3">变化量</th>
                  <th className="py-1.5 pr-3">核对状态</th>
                  <th className="py-1.5">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {result.rows.map((r) => {
                  const stMeta =
                    SHEET_STATUS_META[r.check_sheet.status] ?? SHEET_STATUS_META.observation_only
                  return (
                    <tr key={r.diagnosis_run_id}>
                      <td className="py-2 pr-3 font-medium text-fg whitespace-nowrap">{r.scope_label}</td>
                      <td className="py-2 pr-3 mono whitespace-nowrap">
                        {r.base_period} → {r.target_period}
                      </td>
                      <td className="py-2 pr-3">{fmtNum(r.base_value, r.unit)}</td>
                      <td className="py-2 pr-3 font-semibold">{fmtNum(r.target_value, r.unit)}</td>
                      <td
                        className="py-2 pr-3 font-medium"
                        style={{
                          color:
                            r.delta == null
                              ? 'var(--text-dim)'
                              : r.delta < 0
                                ? 'var(--err)'
                                : 'var(--ok)',
                        }}
                      >
                        {fmtDiff(r.delta, r.check_sheet.delta_unit)}
                      </td>
                      <td className="py-2 pr-3">
                        <span
                          className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                          style={{ background: stMeta.bg, color: stMeta.color }}
                        >
                          {stMeta.label}
                        </span>
                        {r.failure_reasons.length > 0 && (
                          <div className="mt-0.5 max-w-xs text-[10px] text-[var(--err)]">
                            {r.failure_reasons[0].message}
                          </div>
                        )}
                      </td>
                      <td className="py-2 whitespace-nowrap">
                        <Link to={r.link} className="inline-flex items-center gap-1 text-accent hover:underline">
                          <Play size={11} />
                          查看检查与归因单
                          <ExternalLink size={11} />
                        </Link>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  )
}
