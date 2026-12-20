/**
 * 路径 A：通用假设推演工作表（/decisions/worksheets/:worksheetId）。
 *
 * 先定目标（越大越好 / 越小越好 + 多目标权重）与硬约束，再比较行动方案：
 * - 强制区隔「实测」与「假设」参数，未参与公式计算的实测数据单独列示；
 * - 实时滑块联动同步重算（支持切换排名方式、调节目标权重与方向）；
 * - 展示硬约束可行性（不可行方案不标领先）、帕累托前沿、方案关键杠杆与优势/代价；
 * - 展示按量纲自动挂载的合理性提示、方向敏感龙卷风图、方案间胜负翻转临界点与决定性假设；
 * - 构建者可将验证后的工作表（含目标与硬约束）一键升级为受管 `DecisionModel` 草稿。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  ArrowUpRight,
  Ban,
  CheckCircle2,
  FlaskConical,
  Info,
  RotateCcw,
  Save,
  ShieldAlert,
  Sparkles,
  Target,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  ContextMetricItem,
  ExploreResult,
  PlausibilityFinding,
  RankingMode,
  Worksheet,
  WorksheetObjective,
  WorksheetParameter,
} from '../../api/decisions'
import { PageHeader, Spinner, toast } from '../../components/ui'
import { TornadoChart } from '../../decision/components/TornadoChart'
import {
  formatDecisionMetric,
  formatLeverValue,
  formatParamDisplay,
} from '../../decision/components/format'
import { useAtLeast } from '../../store/auth'

const RULE_PACK_LABELS: Record<string, string> = {
  general: '通用边界',
  capacity: '产能负荷',
  conservation: '守恒校核',
  economics: '经济学检查',
  custom: '自定义规则',
}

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
  const [objWeights, setObjWeights] = useState<Record<string, number>>({})
  const [objDirections, setObjDirections] = useState<Record<string, 'maximize' | 'minimize'>>({})
  const [rankingMode, setRankingMode] = useState<RankingMode>('weighted')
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

  const syncLocalStateFromWorksheet = useCallback((ws: Worksheet, ev: ExploreResult) => {
    const initVals: Record<string, number> = {}
    for (const p of ws.parameters) initVals[p.key] = p.value
    setValues(initVals)
    const objs = ws.objectives?.length ? ws.objectives : (ev.objectives ?? [])
    const wMap: Record<string, number> = {}
    const dMap: Record<string, 'maximize' | 'minimize'> = {}
    for (const o of objs) {
      wMap[o.key] = o.weight
      dMap[o.key] = o.direction
    }
    setObjWeights(wMap)
    setObjDirections(dMap)
    setRankingMode(ws.ranking_mode || ev.ranking_mode || 'weighted')
    setPromoteTitle(ws.problem.slice(0, 60))
    setPromoteConstraints((ws.hard_constraints ?? []).join('\n'))
  }, [])

  const loadWorksheet = useCallback(async () => {
    if (!worksheetId) return
    setLoading(true)
    try {
      const res = await api.decisions.getWorksheet(worksheetId)
      setWorksheet(res.worksheet)
      setEvaluation(res.evaluation)
      syncLocalStateFromWorksheet(res.worksheet, res.evaluation)
    } catch (err) {
      toast.error(err)
    } finally {
      setLoading(false)
    }
  }, [syncLocalStateFromWorksheet, worksheetId])

  useEffect(() => {
    void loadWorksheet()
    return () => {
      if (debounceRef.current !== null) window.clearTimeout(debounceRef.current)
    }
  }, [loadWorksheet])

  const scheduleEval = useCallback(
    (
      nextVals: Record<string, number>,
      nextMode: RankingMode,
      nextWeights: Record<string, number>,
      nextDirs: Record<string, 'maximize' | 'minimize'>,
    ) => {
      if (!worksheetId) return
      if (debounceRef.current !== null) window.clearTimeout(debounceRef.current)
      debounceRef.current = window.setTimeout(async () => {
        setEvaluating(true)
        try {
          const ev = await api.decisions.evaluateWorksheet(worksheetId, nextVals, {
            ranking_mode: nextMode,
            objective_weights: nextWeights,
            objective_directions: nextDirs,
          })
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
      scheduleEval(updated, rankingMode, objWeights, objDirections)
      return updated
    })
  }

  const handleRankingModeChange = (mode: RankingMode) => {
    setRankingMode(mode)
    scheduleEval(values, mode, objWeights, objDirections)
  }

  const handleObjectiveWeightChange = (key: string, w: number) => {
    if (!Number.isFinite(w)) return
    setObjWeights((prev) => {
      const next = { ...prev, [key]: w }
      scheduleEval(values, rankingMode, next, objDirections)
      return next
    })
  }

  const handleObjectiveDirectionToggle = (key: string) => {
    setObjDirections((prev) => {
      const cur = prev[key] ?? 'maximize'
      const next: Record<string, 'maximize' | 'minimize'> = {
        ...prev,
        [key]: cur === 'maximize' ? 'minimize' : 'maximize',
      }
      scheduleEval(values, rankingMode, objWeights, next)
      return next
    })
  }

  const baseObjectives = useMemo<WorksheetObjective[]>(() => {
    if (!worksheet) return []
    return worksheet.objectives?.length ? worksheet.objectives : (evaluation?.objectives ?? [])
  }, [evaluation?.objectives, worksheet])

  const isDirty = useMemo(() => {
    if (!worksheet) return false
    const paramsDirty = worksheet.parameters.some((p) => Math.abs((values[p.key] ?? p.value) - p.value) > 1e-9)
    const modeDirty = (worksheet.ranking_mode || 'weighted') !== rankingMode
    const objsDirty = baseObjectives.some(
      (o) =>
        Math.abs((objWeights[o.key] ?? o.weight) - o.weight) > 1e-6 ||
        (objDirections[o.key] ?? o.direction) !== o.direction,
    )
    return paramsDirty || modeDirty || objsDirty
  }, [baseObjectives, objDirections, objWeights, rankingMode, values, worksheet])

  const handleReset = () => {
    if (!worksheet || !evaluation) return
    syncLocalStateFromWorksheet(worksheet, evaluation)
    const origVals: Record<string, number> = {}
    for (const p of worksheet.parameters) origVals[p.key] = p.value
    const origW: Record<string, number> = {}
    const origD: Record<string, 'maximize' | 'minimize'> = {}
    for (const o of baseObjectives) {
      origW[o.key] = o.weight
      origD[o.key] = o.direction
    }
    scheduleEval(origVals, worksheet.ranking_mode || 'weighted', origW, origD)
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
      const updatedObjectives: WorksheetObjective[] = baseObjectives.map((o) => ({
        ...o,
        weight: objWeights[o.key] ?? o.weight,
        direction: objDirections[o.key] ?? o.direction,
      }))
      const res = await api.decisions.updateWorksheet(worksheetId, {
        parameters: updatedParams,
        objectives: updatedObjectives,
        ranking_mode: rankingMode,
      })
      setWorksheet(res.worksheet)
      setEvaluation(res.evaluation)
      syncLocalStateFromWorksheet(res.worksheet, res.evaluation)
      toast.ok('已保存工作表参数与目标设置')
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

  const { activeParams, unusedMeasured } = useMemo(() => {
    if (!worksheet) return { activeParams: [] as WorksheetParameter[], unusedMeasured: [] as WorksheetParameter[] }
    const unusedKeySet = new Set(evaluation?.unused_measured_keys ?? [])
    const active: WorksheetParameter[] = []
    const unused: WorksheetParameter[] = [...(worksheet.unused_measured_parameters ?? [])]
    const seenUnused = new Set(unused.map((p) => p.key))
    for (const p of worksheet.parameters) {
      if (unusedKeySet.has(p.key)) {
        if (!seenUnused.has(p.key)) {
          unused.push(p)
          seenUnused.add(p.key)
        }
      } else {
        active.push(p)
      }
    }
    return { activeParams: active, unusedMeasured: unused }
  }, [evaluation?.unused_measured_keys, worksheet])

  const plausibilityItems = useMemo<PlausibilityFinding[]>(() => {
    if (!evaluation) return []
    if (evaluation.plausibility_findings && evaluation.plausibility_findings.length > 0) {
      return evaluation.plausibility_findings
    }
    return (evaluation.economic_warnings ?? []).map((msg, i) => ({
      rule_pack: 'economics',
      code: `legacy_${i}`,
      severity: 'warning',
      message: msg,
    }))
  }, [evaluation])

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
  const evalObjectives = evaluation.objectives?.length ? evaluation.objectives : baseObjectives
  const totalWeight = evalObjectives.reduce((acc, o) => acc + Math.max(0, objWeights[o.key] ?? o.weight), 0) || 1
  const isMultiObjective = evalObjectives.length >= 2
  const paretoSet = new Set(evaluation.pareto_option_ids ?? [])
  const rootQuestion = worksheet.turn_summary?.root_question || worksheet.turn_summary?.question || ''
  const turnQuestion = worksheet.turn_summary?.question || ''
  const showFollowupNote = Boolean(rootQuestion && turnQuestion && rootQuestion !== turnQuestion)

  return (
    <div className="flex h-full flex-col" data-worksheet-view={worksheet.worksheet_id}>
      <PageHeader
        icon={<FlaskConical size={14} />}
        title={worksheet.problem}
        subtitle="假设推演工作表 · 先定目标与约束再比较方案，不进入正式审批或外部系统写入"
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
          {/* 组合优化降级常驻横幅 */}
          {worksheet.degraded_from_combinatorial && (
            <div
              className="flex items-start gap-2 rounded-lg border px-3 py-2.5 text-xs"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-waiting) 55%, var(--border))',
                background: 'var(--st-waiting-soft)',
              }}
              data-combinatorial-degraded-banner=""
            >
              <AlertTriangle size={14} className="mt-0.5 shrink-0" style={{ color: 'var(--st-waiting)' }} aria-hidden />
              <div className="space-y-0.5">
                <div className="font-semibold text-fg">非全局最优提示（由组合优化问题降级）</div>
                <div className="text-2xs text-dim">
                  本工作表仅对比下方列出的有限候选方案，不代表全局最优排程或分配解；如需全局求解，请联系构建者在受管模型库中注册专用求解器。
                </div>
              </div>
            </div>
          )}

          {/* 顶部来源与工作表定位条 */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-elev px-3 py-2 text-2xs">
            <div className="flex flex-wrap items-center gap-2">
              <span
                className="rounded px-2 py-0.5 font-medium"
                style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
              >
                假设推演工作表 · 非正式审批
              </span>
              {rootQuestion && (
                <span className="text-dim" data-worksheet-source-banner="">
                  源自问数：{rootQuestion}
                  {showFollowupNote ? `（当前轮追问：${turnQuestion}）` : ''}
                  {worksheet.turn_summary?.tables && worksheet.turn_summary.tables.length > 0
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
              <span>{worksheet.generated_by === 'llm' ? '模型辅助建模（经 AST 与量纲校验）' : '确定性通用模板'}</span>
            </div>
          </div>

          {/* 0. 目标与硬约束面板 */}
          <section className="rounded-lg border bg-panel p-3.5 space-y-3" data-worksheet-objectives="">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                <Target size={14} className="text-[var(--accent)]" aria-hidden />
                <span>优化目标与硬约束</span>
              </div>
              {isMultiObjective && (
                <div className="flex items-center gap-1 text-2xs" data-ranking-mode-toggle="">
                  <span className="text-faint">多目标排序：</span>
                  <button
                    type="button"
                    className={`btn btn-xs ${rankingMode === 'weighted' ? 'btn-primary' : 'btn-ghost'}`}
                    onClick={() => handleRankingModeChange('weighted')}
                    data-ranking-mode="weighted"
                  >
                    加权综合
                  </button>
                  <button
                    type="button"
                    className={`btn btn-xs ${rankingMode === 'lexicographic' ? 'btn-primary' : 'btn-ghost'}`}
                    onClick={() => handleRankingModeChange('lexicographic')}
                    data-ranking-mode="lexicographic"
                  >
                    主目标优先（打平比次目标）
                  </button>
                </div>
              )}
            </div>

            <div className="grid gap-2 sm:grid-cols-2">
              {evalObjectives.map((obj) => {
                const curDir = objDirections[obj.key] ?? obj.direction
                const curWeight = objWeights[obj.key] ?? obj.weight
                const sharePct = Math.round((Math.max(0, curWeight) / totalWeight) * 100)
                return (
                  <div
                    key={obj.key}
                    className="rounded-md border bg-bg p-2.5 text-2xs space-y-1.5"
                    data-objective-item={obj.key}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <div className="flex items-center gap-1.5">
                        <span className="font-semibold text-fg">{obj.label}</span>
                        {obj.unit && <span className="text-faint">（{obj.unit}）</span>}
                      </div>
                      <button
                        type="button"
                        className="inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 font-medium text-fg hover:border-[var(--accent)]"
                        onClick={() => handleObjectiveDirectionToggle(obj.key)}
                        title="点击切换该目标的优化方向"
                        data-obj-direction={obj.key}
                      >
                        {curDir === 'maximize' ? (
                          <>
                            <ArrowUp size={10} className="text-[var(--st-done)]" aria-hidden /> 越大越好
                          </>
                        ) : (
                          <>
                            <ArrowDown size={10} className="text-[var(--accent)]" aria-hidden /> 越小越好
                          </>
                        )}
                      </button>
                    </div>
                    {isMultiObjective && (
                      <div className="flex items-center gap-2">
                        <span className="text-faint shrink-0">权重</span>
                        <input
                          type="range"
                          min={0.05}
                          max={1}
                          step={0.05}
                          value={Math.min(1, Math.max(0.05, curWeight))}
                          onChange={(e) => handleObjectiveWeightChange(obj.key, Number(e.target.value))}
                          className="flex-1 accent-[var(--accent)]"
                          aria-label={`${obj.label} 权重`}
                          data-obj-weight={obj.key}
                        />
                        <span className="tnum w-10 text-right font-medium text-fg">{sharePct}%</span>
                      </div>
                    )}
                  </div>
                )
              })}
            </div>

            <div className="flex flex-wrap items-center gap-1.5 border-t pt-2 text-2xs" data-worksheet-constraints="">
              <span className="font-medium text-dim">硬约束（违反则不可行，严禁标为领先）：</span>
              {(worksheet.hard_constraints?.length ?? 0) === 0 ? (
                <span className="text-faint">当前未设置硬约束</span>
              ) : (
                worksheet.hard_constraints!.map((c, idx) => (
                  <span key={idx} className="mono rounded border bg-bg px-2 py-0.5 text-fg">
                    {c}
                  </span>
                ))
              )}
            </div>
          </section>

          {/* 合理性检查提示（按量纲自动挂载规则包） */}
          {plausibilityItems.length > 0 && (
            <div
              className="space-y-1.5 rounded-lg border p-3 text-xs"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
                background: 'var(--st-waiting-soft)',
              }}
              data-worksheet-plausibility=""
            >
              <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-waiting)' }}>
                <ShieldAlert size={13} aria-hidden /> 合理性检查提示（{plausibilityItems.length} 条）
              </div>
              <ul className="space-y-1 text-2xs text-fg">
                {plausibilityItems.map((item, idx) => (
                  <li key={idx} className="flex items-start gap-1.5 leading-relaxed">
                    <span className="chip shrink-0">{RULE_PACK_LABELS[item.rule_pack] ?? item.rule_pack}</span>
                    <span>{item.message}</span>
                  </li>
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
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-semibold text-fg">方案实时推演对比</div>
              {isMultiObjective && (
                <span className="text-2xs text-faint">
                  当前排名规则：{rankingMode === 'lexicographic' ? '主目标优先（打平比次目标）' : '多目标加权综合'}
                </span>
              )}
            </div>

            {evaluation.no_feasible_option && (
              <div
                className="flex items-center gap-2 rounded-lg border px-3 py-2 text-xs font-medium"
                style={{
                  color: 'var(--st-failed)',
                  borderColor: 'color-mix(in srgb, var(--st-failed) 45%, var(--border))',
                  background: 'var(--st-failed-soft)',
                }}
                data-no-feasible-banner=""
              >
                <Ban size={14} aria-hidden />
                <span>当前约束下无可行解：全部候选方案（含维持现状）均违反硬约束，请调整参数或放宽约束条件。</span>
              </div>
            )}

            {!evaluation.no_feasible_option && evaluation.no_feasible_improvement && (
              <div
                className="flex items-center gap-2 rounded-lg border px-3 py-2 text-xs font-medium"
                style={{
                  color: 'var(--st-waiting)',
                  borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
                  background: 'var(--st-waiting-soft)',
                }}
                data-no-feasible-improvement=""
              >
                <AlertTriangle size={14} aria-hidden />
                <span>当前约束下无可行改进方案：非基线行动方案均违反硬约束，目前仅维持现状可行。</span>
              </div>
            )}

            <div className="grid gap-3 md:grid-cols-3">
              {worksheet.options.map((opt) => {
                const metrics = evaluation.per_option[opt.option_id] ?? {}
                const feas = evaluation.feasibility?.[opt.option_id] ?? { feasible: true, violations: [] }
                const isBest = feas.feasible && evaluation.best_option_id === opt.option_id
                const isPareto = isMultiObjective && feas.feasible && paretoSet.has(opt.option_id)
                const outVal = metrics[evaluation.outcome_key]
                const baseOutVal = baselineMetrics[evaluation.outcome_key]
                const delta = outVal != null && baseOutVal != null ? outVal - baseOutVal : null
                const leverEntries = Object.entries(opt.levers ?? {})
                const hasProsCons = (opt.pros?.length ?? 0) > 0 || (opt.cons?.length ?? 0) > 0
                return (
                  <div
                    key={opt.option_id}
                    className={`rounded-lg border p-3.5 space-y-2.5 ${
                      !feas.feasible
                        ? 'border-[var(--st-failed)]/50 bg-panel opacity-85'
                        : isBest
                          ? 'border-[var(--st-done)] bg-panel'
                          : 'bg-panel'
                    }`}
                    data-worksheet-option={opt.option_id}
                    data-option-feasible={feas.feasible ? 'true' : 'false'}
                  >
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="mono text-xs font-semibold text-fg">{opt.option_id}</span>
                        {!feas.feasible && (
                          <span
                            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                            style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                            data-option-infeasible=""
                          >
                            <Ban size={10} aria-hidden /> 不可行
                          </span>
                        )}
                        {isBest && (
                          <span
                            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                            style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                            data-option-winner=""
                          >
                            <CheckCircle2 size={10} aria-hidden />
                            {isMultiObjective
                              ? rankingMode === 'lexicographic'
                                ? '当前领先（主目标优先）'
                                : '当前领先（加权结果）'
                              : '当前领先'}
                          </span>
                        )}
                        {isPareto && (
                          <span
                            className="rounded px-1.5 py-0.5 text-2xs font-medium"
                            style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
                            data-option-pareto=""
                          >
                            帕累托前沿
                          </span>
                        )}
                        {opt.is_baseline && <span className="chip">维持现状基线</span>}
                      </div>
                      <div className="text-xs leading-relaxed text-fg">{opt.summary}</div>
                    </div>

                    {!feas.feasible && feas.violations.length > 0 && (
                      <div
                        className="rounded-md border p-2 text-2xs space-y-0.5"
                        style={{
                          color: 'var(--st-failed)',
                          borderColor: 'color-mix(in srgb, var(--st-failed) 40%, var(--border))',
                          background: 'var(--st-failed-soft)',
                        }}
                      >
                        {feas.violations.map((v, i) => (
                          <div key={i}>· {v}</div>
                        ))}
                      </div>
                    )}

                    <div className="rounded-md border bg-bg p-2.5">
                      <div className="flex items-center justify-between text-2xs text-dim">
                        <span>{evaluation.outcome_label}</span>
                        <span>{evaluation.outcome_direction === 'minimize' ? '↓ 越小越好' : '↑ 越大越好'}</span>
                      </div>
                      <div className="tnum mt-0.5 text-lg font-semibold text-fg">
                        {formatDecisionMetric(
                          outVal,
                          outcomeSpec?.format,
                          outcomeSpec?.unit || evaluation.outcome_unit,
                          evaluation.outcome_key,
                        )}
                      </div>
                      {!opt.is_baseline && delta != null && Math.abs(delta) > 1e-6 && (
                        <div className="tnum text-2xs text-faint">
                          较基线 {delta > 0 ? '+' : ''}
                          {formatDecisionMetric(
                            delta,
                            outcomeSpec?.format,
                            outcomeSpec?.unit || evaluation.outcome_unit,
                            evaluation.outcome_key,
                          )}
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
                              {formatDecisionMetric(metrics[m.key], m.format, m.unit, m.key)}
                            </dd>
                          </div>
                        ))}
                    </dl>

                    {/* 方案关键假设杠杆小表 */}
                    {leverEntries.length > 0 && (
                      <div className="rounded border bg-bg/60 p-2 space-y-1 text-2xs" data-option-levers="">
                        <div className="font-medium text-dim">方案关键假设</div>
                        {leverEntries.map(([lk, lv]) => {
                          const meta = opt.lever_meta?.[lk]
                          return (
                            <div key={lk} className="flex items-center justify-between gap-2">
                              <span className="truncate text-faint">{meta?.label || lk}</span>
                              <span className="tnum font-medium text-fg">{formatLeverValue(lk, lv, meta)}</span>
                            </div>
                          )
                        })}
                      </div>
                    )}

                    {/* 完整优势 / 代价拆解（旧数据回退完整展示 trade_offs） */}
                    {hasProsCons ? (
                      <div className="border-t pt-2 space-y-1.5 text-2xs leading-relaxed" data-option-tradeoffs="">
                        {(opt.pros?.length ?? 0) > 0 && (
                          <div className="space-y-0.5">
                            <div className="font-medium" style={{ color: 'var(--st-done)' }}>优势</div>
                            {opt.pros!.map((p, idx) => (
                              <div key={idx} className="text-dim">+ {p}</div>
                            ))}
                          </div>
                        )}
                        {(opt.cons?.length ?? 0) > 0 && (
                          <div className="space-y-0.5">
                            <div className="font-medium" style={{ color: 'var(--st-waiting)' }}>代价与风险</div>
                            {opt.cons!.map((c, idx) => (
                              <div key={idx} className="text-dim">− {c}</div>
                            ))}
                          </div>
                        )}
                      </div>
                    ) : opt.trade_offs && opt.trade_offs.length > 0 ? (
                      <div className="border-t pt-2 space-y-0.5 text-2xs leading-relaxed text-faint" data-option-tradeoffs="">
                        <div className="font-medium text-dim">权衡与代价</div>
                        {opt.trade_offs.map((t, idx) => (
                          <div key={idx}>· {t}</div>
                        ))}
                      </div>
                    ) : null}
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
              {activeParams.map((p) => {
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
                      <span className="w-12 text-2xs text-faint">{p.unit || ''}</span>
                    </div>
                  </div>
                )
              })}
            </div>

            {/* 未参与计算的实测数据单独列示，不展示无效滑块 */}
            {unusedMeasured.length > 0 && (
              <div className="rounded-md border border-dashed bg-bg p-3 space-y-1.5 text-2xs" data-unused-measured="">
                <div className="flex items-center gap-1.5 font-medium text-dim">
                  <Info size={12} aria-hidden />
                  <span>已带入但未参与当前公式计算的实测数据（模型未引用该实测值，仅作背景参考）</span>
                </div>
                <div className="grid gap-1.5 sm:grid-cols-2">
                  {unusedMeasured.map((p) => (
                    <div key={p.key} className="flex items-center justify-between gap-2 rounded border bg-panel px-2.5 py-1.5">
                      <div className="min-w-0">
                        <div className="truncate font-medium text-fg">{p.label}</div>
                        <div className="truncate text-faint">{p.source}</div>
                      </div>
                      <span className="tnum shrink-0 font-semibold text-fg">
                        {formatParamDisplay(p.value, p.unit, p.dimension)}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </section>

          {/* 4. 龙卷风敏感性 + 胜负翻转与盈亏平衡临界点 */}
          <div className="grid gap-4 lg:grid-cols-2">
            <section className="rounded-lg border bg-panel p-4 space-y-2.5">
              <h2 className="text-xs font-semibold text-fg">单因素敏感性（龙卷风分析）</h2>
              <p className="text-2xs text-faint">
                逐一将单个参数从下界拨动到上界，衡量对主目标「{evaluation.outcome_label}」的影响幅度
              </p>
              <TornadoChart
                bars={evaluation.tornado}
                outcomeFormat={outcomeSpec?.format}
                outcomeUnit={outcomeSpec?.unit || evaluation.outcome_unit}
                outcomeKey={evaluation.outcome_key}
                outcomeDirection={evaluation.outcome_direction}
              />
            </section>

            <section className="rounded-lg border bg-panel p-4 space-y-2.5" data-worksheet-breakeven="">
              <h2 className="text-xs font-semibold text-fg">排序翻转与盈亏平衡临界点</h2>
              <p className="text-2xs text-faint">
                与左侧龙卷风共用同一套目标与约束规则，精确求解最优方案切换及优于基线的参数门槛
              </p>
              {evaluation.break_even.length === 0 ? (
                <div className="rounded border border-dashed bg-bg p-3 text-2xs text-faint">
                  在当前参数区间内，最优方案及各方案相对基线的排序稳定，未出现翻转临界点。
                </div>
              ) : (
                <ul className="space-y-2 text-xs">
                  {evaluation.break_even.map((be, idx) => (
                    <li
                      key={idx}
                      className="flex items-start gap-2 rounded-md border bg-bg p-2.5 leading-relaxed text-fg"
                      data-breakeven-kind={be.kind || 'vs_baseline'}
                    >
                      <span
                        className="mt-0.5 shrink-0 rounded px-1.5 py-0.5 text-2xs font-medium"
                        style={
                          be.kind === 'rank_flip'
                            ? { color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }
                            : { color: 'var(--accent)', background: 'var(--st-running-soft)' }
                        }
                      >
                        {be.kind === 'rank_flip' ? '胜负翻转' : '优于基线'}
                      </span>
                      <span>{be.summary}</span>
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
                  <span className="font-medium text-dim">硬约束表达式（每行一条，例如 line_utilization &lt;= 1.0）</span>
                  <textarea
                    rows={2}
                    className="field mono w-full text-xs"
                    value={promoteConstraints}
                    onChange={(e) => setPromoteConstraints(e.target.value)}
                    placeholder="line_utilization <= 1.0"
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
