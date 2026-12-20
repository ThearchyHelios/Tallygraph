/**
 * 路径 A：假设推演工作表（/decisions/worksheets/:worksheetId）。
 *
 * 定位：针对开放式经营目标或尚无受管模型的探索性问题：
 * - 强制区隔「实测」与「假设」参数来源；
 * - 实时滑块联动同步重算（毫秒级确定性求值）；
 * - 展示单因素龙卷风敏感性、二分盈亏平衡临界点与「先补这些数据」决定性假设提醒；
 * - 明确不含蒙特卡洛仿真选择器、不含审批签批与外部写回；
 * - 构建者可将验证后的工作表一键升级为受管 `DecisionModel` 草稿。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowLeft,
  ArrowUpRight,
  CheckCircle2,
  FlaskConical,
  RotateCcw,
  Save,
  Sparkles,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  ContextMetricItem,
  ExploreResult,
  Worksheet,
  WorksheetParameter,
} from '../../api/decisions'
import { PageHeader, Spinner, toast } from '../../components/ui'
import { TornadoChart } from '../../decision/components/TornadoChart'
import { formatDecisionMetric, formatParamDisplay } from '../../decision/components/format'
import { useAtLeast } from '../../store/auth'

function smartStep(lo: number, hi: number, dim?: string): number {
  const span = Math.abs(hi - lo)
  if (dim === 'rate' || span <= 1) return 0.005
  if (span <= 20) return 0.1
  if (span <= 500) return 1
  if (span <= 10_000) return 10
  return Math.max(100, Math.round(span / 100))
}

export function WorksheetView() {
  const { worksheetId } = useParams<{ worksheetId: string }>()
  const navigate = useNavigate()
  const isBuilder = useAtLeast('builder')

  const [worksheet, setWorksheet] = useState<Worksheet | null>(null)
  const [evaluation, setEvaluation] = useState<ExploreResult | null>(null)
  const [values, setValues] = useState<Record<string, number>>({})
  const [loading, setLoading] = useState(true)
  const [evaluating, setEvaluating] = useState(false)
  const [saving, setSaving] = useState(false)

  // 升级为受管模型抽屉状态
  const [promoteOpen, setPromoteOpen] = useState(false)
  const [promoting, setPromoting] = useState(false)
  const [promoteTitle, setPromoteTitle] = useState('')
  const [promoteIndustry, setPromoteIndustry] = useState('企业自定义')
  const [promoteApprover, setPromoteApprover] = useState('业务负责人审批')
  const [promoteConstraints, setPromoteConstraints] = useState('')
  const [promoteBindings, setPromoteBindings] = useState<Record<string, string>>({})
  const [catalogMetrics, setCatalogMetrics] = useState<ContextMetricItem[]>([])

  const debounceRef = useRef<number | null>(null)

  const loadWorksheet = useCallback(async () => {
    if (!worksheetId) return
    setLoading(true)
    try {
      const res = await api.decisions.getWorksheet(worksheetId)
      setWorksheet(res.worksheet)
      setEvaluation(res.evaluation)
      const initVals: Record<string, number> = {}
      for (const p of res.worksheet.parameters) initVals[p.key] = p.value
      setValues(initVals)
      setPromoteTitle(res.worksheet.problem.slice(0, 60))
    } catch (err) {
      toast.error(err)
    } finally {
      setLoading(false)
    }
  }, [worksheetId])

  useEffect(() => {
    void loadWorksheet()
    return () => {
      if (debounceRef.current !== null) window.clearTimeout(debounceRef.current)
    }
  }, [loadWorksheet])

  const scheduleEval = useCallback(
    (nextVals: Record<string, number>) => {
      if (!worksheetId) return
      if (debounceRef.current !== null) window.clearTimeout(debounceRef.current)
      debounceRef.current = window.setTimeout(async () => {
        setEvaluating(true)
        try {
          const ev = await api.decisions.evaluateWorksheet(worksheetId, nextVals)
          setEvaluation(ev)
        } catch (err) {
          toast.error(err)
        } finally {
          setEvaluating(false)
        }
      }, 110)
    },
    [worksheetId],
  )

  const handleParamChange = (key: string, nextVal: number) => {
    if (!Number.isFinite(nextVal)) return
    setValues((prev) => {
      const updated = { ...prev, [key]: nextVal }
      scheduleEval(updated)
      return updated
    })
  }

  const isDirty = useMemo(() => {
    if (!worksheet) return false
    return worksheet.parameters.some((p) => Math.abs((values[p.key] ?? p.value) - p.value) > 1e-9)
  }, [values, worksheet])

  const handleReset = () => {
    if (!worksheet) return
    const orig: Record<string, number> = {}
    for (const p of worksheet.parameters) orig[p.key] = p.value
    setValues(orig)
    scheduleEval(orig)
  }

  const handleSave = async () => {
    if (!worksheet || !worksheetId) return
    setSaving(true)
    try {
      const updatedParams: WorksheetParameter[] = worksheet.parameters.map((p) => {
        const cur = values[p.key] ?? p.value
        const changed = Math.abs(cur - p.value) > 1e-9
        return {
          ...p,
          value: cur,
          provenance: changed && p.provenance === 'measured' ? 'assumption' : p.provenance,
          source: changed ? '用户填写' : p.source,
        }
      })
      const res = await api.decisions.updateWorksheet(worksheetId, { parameters: updatedParams })
      setWorksheet(res.worksheet)
      setEvaluation(res.evaluation)
      toast.ok('已保存假设推演参数')
    } catch (err) {
      toast.error(err)
    } finally {
      setSaving(false)
    }
  }

  const openPromotePanel = async () => {
    setPromoteOpen(true)
    if (catalogMetrics.length === 0) {
      try {
        const ctx = await api.decisions.context()
        setCatalogMetrics((ctx.metrics ?? []).filter((m) => m.actionable !== false))
      } catch {
        /* 指标列表加载失败不影响手工升级 */
      }
    }
  }

  const handlePromoteSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!worksheetId) return
    setPromoting(true)
    try {
      const constraints = promoteConstraints
        .split('\n')
        .map((s) => s.trim())
        .filter(Boolean)
      const res = await api.decisions.promoteWorksheet(worksheetId, {
        title: promoteTitle.trim() || undefined,
        industry: promoteIndustry.trim() || '企业自定义',
        approver_role: promoteApprover.trim() || '业务负责人审批',
        fact_bindings: promoteBindings,
        hard_constraints: constraints,
      })
      toast.ok(`已升级为受管模型草稿「${res.model.title}」，请在模型库中补全并发布`)
      navigate(`/decisions/models?edit=${encodeURIComponent(res.model.model_id)}`)
    } catch (err) {
      toast.error(err)
    } finally {
      setPromoting(false)
    }
  }

  const outcomeSpec = useMemo(() => {
    if (!worksheet || !evaluation) return null
    return worksheet.ui_metrics.find((m) => m.key === evaluation.outcome_key) ?? null
  }, [evaluation, worksheet])

  if (loading) {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-sm text-dim">
        <Spinner /> 正在载入假设推演工作表…
      </div>
    )
  }

  if (!worksheet || !evaluation) {
    return (
      <div className="p-6 space-y-3">
        <div className="text-sm text-fg">未找到该假设推演工作表。</div>
        <Link to="/decisions" className="btn btn-sm">
          <ArrowLeft size={12} /> 返回决策主页
        </Link>
      </div>
    )
  }

  const baselineMetrics = evaluation.baseline_option_id
    ? evaluation.per_option[evaluation.baseline_option_id] ?? {}
    : {}

  return (
    <div className="flex h-full flex-col" data-worksheet-view={worksheet.worksheet_id}>
      <PageHeader
        icon={<FlaskConical size={14} />}
        title={worksheet.problem}
        subtitle="假设推演工作表 · 用于理清关键变量与盈亏平衡，不进入正式审批或外部系统写入"
        actions={
          <div className="flex items-center gap-2">
            <Link to="/decisions" className="btn btn-xs btn-ghost">
              <ArrowLeft size={12} aria-hidden /> 返回主页
            </Link>
            {isBuilder && (
              <button
                type="button"
                className="btn btn-xs btn-primary"
                onClick={() => void openPromotePanel()}
                data-worksheet-promote=""
              >
                <ArrowUpRight size={12} aria-hidden /> 升级为受管模型
              </button>
            )}
          </div>
        }
      />

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-5xl space-y-4 p-4">
          {/* 顶部来源与工作表定位条 */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-elev px-3 py-2 text-2xs">
            <div className="flex flex-wrap items-center gap-2">
              <span
                className="rounded px-2 py-0.5 font-medium"
                style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
              >
                假设推演工作表 · 非正式审批
              </span>
              {worksheet.turn_summary?.question && (
                <span className="text-dim">
                  源自问数：{worksheet.turn_summary.question}
                  {worksheet.turn_summary.tables && worksheet.turn_summary.tables.length > 0
                    ? `（涉及表：${worksheet.turn_summary.tables.join('、')}）`
                    : ''}
                </span>
              )}
            </div>
            <div className="flex items-center gap-2 text-faint">
              {evaluating && (
                <span className="inline-flex items-center gap-1 text-[var(--accent)]">
                  <Spinner size={10} /> 实时重算中…
                </span>
              )}
              <span>{worksheet.generated_by === 'llm' ? '模型辅助建模（经 AST 与量纲校验）' : '确定性模板建模'}</span>
            </div>
          </div>

          {/* 经济学提醒（若有） */}
          {evaluation.economic_warnings.length > 0 && (
            <div
              className="space-y-1 rounded-lg border p-3 text-xs"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
                background: 'var(--st-waiting-soft)',
              }}
              data-worksheet-econ-warnings=""
            >
              <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-waiting)' }}>
                <AlertTriangle size={13} aria-hidden /> 经济合理性提示
              </div>
              <ul className="space-y-0.5 text-2xs text-fg">
                {evaluation.economic_warnings.map((w, idx) => (
                  <li key={idx}>· {w}</li>
                ))}
              </ul>
            </div>
          )}

          {/* 1. 先补这些数据（决定结论的假设） */}
          {evaluation.decisive_assumptions.length > 0 && (
            <section
              className="rounded-lg border border-[var(--accent)]/40 bg-panel p-3.5 space-y-2"
              data-worksheet-decisive=""
            >
              <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                <Sparkles size={14} className="text-[var(--accent)]" aria-hidden />
                <span>先补这些数据（最影响当前结论的假设）</span>
              </div>
              <div className="grid gap-2 sm:grid-cols-2">
                {evaluation.decisive_assumptions.map((item) => (
                  <div key={item.param_key} className="rounded-md border bg-bg p-2.5 text-2xs space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-semibold text-fg">{item.param_label}</span>
                      <span
                        className="rounded px-1.5 py-0.5 font-medium"
                        style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
                      >
                        假设 · {item.source}
                      </span>
                      {item.flips_winner && (
                        <span
                          className="rounded px-1.5 py-0.5 font-medium"
                          style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                        >
                          会翻转最优方案
                        </span>
                      )}
                    </div>
                    <div className="leading-relaxed text-dim">{item.hint}</div>
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* 2. 候选方案实时对比 */}
          <section className="space-y-2" data-worksheet-options="">
            <div className="text-xs font-semibold text-fg">方案实时推演对比</div>
            <div className="grid gap-3 md:grid-cols-3">
              {worksheet.options.map((opt) => {
                const metrics = evaluation.per_option[opt.option_id] ?? {}
                const isBest = evaluation.best_option_id === opt.option_id
                const outVal = metrics[evaluation.outcome_key]
                const baseOutVal = baselineMetrics[evaluation.outcome_key]
                const delta = outVal != null && baseOutVal != null ? outVal - baseOutVal : null
                return (
                  <div
                    key={opt.option_id}
                    className={`rounded-lg border p-3.5 space-y-2.5 ${
                      isBest ? 'border-[var(--st-done)] bg-panel' : 'bg-panel'
                    }`}
                    data-worksheet-option={opt.option_id}
                  >
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="mono text-xs font-semibold text-fg">{opt.option_id}</span>
                        {isBest && (
                          <span
                            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                            style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                          >
                            <CheckCircle2 size={10} aria-hidden /> 当前领先
                          </span>
                        )}
                        {opt.is_baseline && <span className="chip">维持现状基线</span>}
                      </div>
                      <div className="text-xs leading-relaxed text-fg">{opt.summary}</div>
                    </div>

                    <div className="rounded-md border bg-bg p-2.5">
                      <div className="text-2xs text-dim">{evaluation.outcome_label}</div>
                      <div className="tnum mt-0.5 text-lg font-semibold text-fg">
                        {formatDecisionMetric(outVal, outcomeSpec?.format, outcomeSpec?.unit || evaluation.outcome_unit)}
                      </div>
                      {!opt.is_baseline && delta != null && Math.abs(delta) > 1e-6 && (
                        <div className="tnum text-2xs text-faint">
                          较基线 {delta > 0 ? '+' : ''}
                          {formatDecisionMetric(delta, outcomeSpec?.format, outcomeSpec?.unit || evaluation.outcome_unit)}
                        </div>
                      )}
                    </div>

                    <dl className="space-y-1 text-2xs">
                      {worksheet.ui_metrics
                        .filter((m) => m.key !== evaluation.outcome_key)
                        .map((m) => (
                          <div key={m.key} className="flex items-center justify-between gap-2">
                            <dt className="text-dim">{m.label}</dt>
                            <dd className="tnum font-medium text-fg">
                              {formatDecisionMetric(metrics[m.key], m.format, m.unit)}
                            </dd>
                          </div>
                        ))}
                    </dl>

                    {opt.trade_offs && opt.trade_offs.length > 0 && (
                      <div className="border-t pt-2 text-2xs leading-relaxed text-faint">
                        权衡：{opt.trade_offs[0]}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </section>

          {/* 3. 参数与假设实时调节（强制标明 实测 vs 假设） */}
          <section className="rounded-lg border bg-panel p-4 space-y-3" data-worksheet-params="">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-xs font-semibold text-fg">参数与假设调节（拖动滑块即时重算）</h2>
                <p className="text-2xs text-faint">
                  绿色标签来自问数查询或受管口径实测；琥珀色标签为参考假设，修改后点击保存即可固化到工作表
                </p>
              </div>
              <div className="flex items-center gap-1.5">
                {isDirty && (
                  <button type="button" className="btn btn-xs btn-ghost" onClick={handleReset}>
                    <RotateCcw size={11} aria-hidden /> 重置
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-xs btn-primary"
                  disabled={!isDirty || saving}
                  onClick={() => void handleSave()}
                  data-worksheet-save=""
                >
                  {saving ? <Spinner size={11} /> : <Save size={11} aria-hidden />} 保存改动
                </button>
              </div>
            </div>

            <div className="divide-y">
              {worksheet.parameters.map((p) => {
                const cur = values[p.key] ?? p.value
                const changed = Math.abs(cur - p.value) > 1e-9
                const effectiveMeasured = p.provenance === 'measured' && !changed
                const [lo, hi] = p.range
                const step = smartStep(lo, hi, p.dimension)
                return (
                  <div
                    key={p.key}
                    className="grid gap-2 py-3 first:pt-1 last:pb-1 sm:grid-cols-12 sm:items-center"
                    data-worksheet-param={p.key}
                    data-provenance={effectiveMeasured ? 'measured' : 'assumption'}
                  >
                    <div className="sm:col-span-5 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-xs font-medium text-fg">{p.label}</span>
                        <span
                          className="rounded px-1.5 py-0.5 text-2xs font-medium"
                          style={{
                            color: effectiveMeasured ? 'var(--st-done)' : 'var(--st-waiting)',
                            background: effectiveMeasured ? 'var(--st-done-soft)' : 'var(--st-waiting-soft)',
                          }}
                        >
                          {effectiveMeasured ? '实测' : changed ? '假设 · 已调整' : '假设'}
                        </span>
                      </div>
                      <div className="text-2xs text-faint">
                        来源：{changed ? '当前页面临时调整' : p.source}
                        {p.note ? ` · ${p.note}` : ''}
                      </div>
                    </div>

                    <div className="sm:col-span-4 flex items-center gap-2">
                      <span className="tnum text-2xs text-faint">{formatParamDisplay(lo, p.unit, p.dimension)}</span>
                      <input
                        type="range"
                        aria-label={`调节 ${p.label}`}
                        min={lo}
                        max={hi}
                        step={step}
                        value={Math.min(hi, Math.max(lo, cur))}
                        onChange={(e) => handleParamChange(p.key, Number(e.target.value))}
                        className="flex-1 accent-[var(--accent)]"
                        data-param-slider={p.key}
                      />
                      <span className="tnum text-2xs text-faint">{formatParamDisplay(hi, p.unit, p.dimension)}</span>
                    </div>

                    <div className="sm:col-span-3 flex items-center justify-end gap-1.5">
                      <input
                        type="number"
                        step={step}
                        aria-label={`${p.label} 数值`}
                        className="field tnum w-28 py-1 text-right text-xs"
                        value={cur}
                        onChange={(e) => handleParamChange(p.key, Number(e.target.value))}
                        data-param-number={p.key}
                      />
                      <span className="w-10 text-2xs text-faint">{p.unit || ''}</span>
                    </div>
                  </div>
                )
              })}
            </div>
          </section>

          {/* 4. 龙卷风敏感性 + 盈亏平衡临界点 */}
          <div className="grid gap-4 lg:grid-cols-2">
            <section className="rounded-lg border bg-panel p-4 space-y-2.5">
              <h2 className="text-xs font-semibold text-fg">单因素敏感性（龙卷风分析）</h2>
              <p className="text-2xs text-faint">
                逐一将单个参数从下界拨动到上界，衡量对「{evaluation.outcome_label}」的影响幅度
              </p>
              <TornadoChart
                bars={evaluation.tornado}
                outcomeFormat={outcomeSpec?.format}
                outcomeUnit={outcomeSpec?.unit || evaluation.outcome_unit}
              />
            </section>

            <section className="rounded-lg border bg-panel p-4 space-y-2.5" data-worksheet-breakeven="">
              <h2 className="text-xs font-semibold text-fg">盈亏平衡与排序翻转临界点</h2>
              <p className="text-2xs text-faint">
                通过二分精确求解各方案优于「维持现状」的参数门槛值
              </p>
              {evaluation.break_even.length === 0 ? (
                <div className="rounded border border-dashed bg-bg p-3 text-2xs text-faint">
                  在当前参数区间内，各方案与基线的相对排序稳定，未出现盈亏平衡翻转点。
                </div>
              ) : (
                <ul className="space-y-2 text-xs">
                  {evaluation.break_even.map((be, idx) => (
                    <li key={idx} className="rounded-md border bg-bg p-2.5 leading-relaxed text-fg">
                      {be.summary}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>

          {/* 5. 透明计算公式折叠区 */}
          <details className="rounded-lg border bg-panel p-3 text-xs">
            <summary className="cursor-pointer font-medium text-dim select-none">
              查看确定性计算公式与建模备注（{Object.keys(worksheet.formulas).length} 条 AST 公式）
            </summary>
            <div className="mt-2.5 space-y-2 border-t pt-2.5">
              <div className="space-y-1">
                {Object.entries(worksheet.formulas).map(([k, expr]) => (
                  <div key={k} className="mono rounded bg-bg px-2 py-1 text-2xs text-fg">
                    {k} = {expr}
                  </div>
                ))}
              </div>
              {worksheet.notes.length > 0 && (
                <ul className="space-y-0.5 text-2xs text-faint">
                  {worksheet.notes.map((n, i) => (
                    <li key={i}>· {n}</li>
                  ))}
                </ul>
              )}
            </div>
          </details>

          {/* 6. 构建者升级为受管模型抽屉 */}
          {promoteOpen && isBuilder && (
            <section
              className="rounded-lg border border-[var(--accent)] bg-panel p-4 space-y-3"
              data-promote-drawer=""
            >
              <div className="flex items-center justify-between">
                <div className="text-xs font-semibold text-fg">将当前推演工作表升级为受管决策模型草稿</div>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setPromoteOpen(false)}>
                  取消
                </button>
              </div>
              <form className="space-y-3" onSubmit={(e) => void handlePromoteSubmit(e)}>
                <div className="grid gap-3 sm:grid-cols-3">
                  <label className="space-y-1 text-2xs">
                    <span className="font-medium text-dim">模型名称</span>
                    <input
                      type="text"
                      className="field w-full text-xs"
                      value={promoteTitle}
                      onChange={(e) => setPromoteTitle(e.target.value)}
                      required
                    />
                  </label>
                  <label className="space-y-1 text-2xs">
                    <span className="font-medium text-dim">所属业务领域</span>
                    <input
                      type="text"
                      className="field w-full text-xs"
                      value={promoteIndustry}
                      onChange={(e) => setPromoteIndustry(e.target.value)}
                    />
                  </label>
                  <label className="space-y-1 text-2xs">
                    <span className="font-medium text-dim">默认审批角色</span>
                    <input
                      type="text"
                      className="field w-full text-xs"
                      value={promoteApprover}
                      onChange={(e) => setPromoteApprover(e.target.value)}
                    />
                  </label>
                </div>

                {catalogMetrics.length > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-2xs font-medium text-dim">可选：将参数绑定到受管语义指标（metric://）</div>
                    <div className="grid gap-2 sm:grid-cols-2">
                      {worksheet.parameters.map((p) => (
                        <label key={p.key} className="flex items-center justify-between gap-2 rounded border bg-bg px-2 py-1.5 text-2xs">
                          <span className="truncate font-medium text-fg">{p.label}</span>
                          <select
                            className="field w-48 py-0.5 text-2xs"
                            value={promoteBindings[p.key] ?? ''}
                            onChange={(e) =>
                              setPromoteBindings((prev) => ({
                                ...prev,
                                [p.key]: e.target.value,
                              }))
                            }
                          >
                            <option value="">暂不绑定（评估时手工填）</option>
                            {catalogMetrics.map((m) => (
                              <option key={m.key} value={`metric://${m.key}`}>
                                {m.name}（{m.key}）
                              </option>
                            ))}
                          </select>
                        </label>
                      ))}
                    </div>
                  </div>
                )}

                <label className="block space-y-1 text-2xs">
                  <span className="font-medium text-dim">可选：硬约束表达式（每行一条，例如 net_value_cny &gt;= 0）</span>
                  <textarea
                    rows={2}
                    className="field mono w-full text-xs"
                    value={promoteConstraints}
                    onChange={(e) => setPromoteConstraints(e.target.value)}
                    placeholder="estimated_net_value_cny >= 0"
                  />
                </label>

                <div className="flex justify-end gap-2">
                  <button type="button" className="btn btn-xs btn-ghost" onClick={() => setPromoteOpen(false)}>
                    取消
                  </button>
                  <button type="submit" className="btn btn-xs btn-primary" disabled={promoting}>
                    {promoting ? <Spinner size={11} /> : <ArrowUpRight size={11} aria-hidden />}
                    创建受管模型草稿并前往模型库
                  </button>
                </div>
              </form>
            </section>
          )}
        </div>
      </div>
    </div>
  )
}
