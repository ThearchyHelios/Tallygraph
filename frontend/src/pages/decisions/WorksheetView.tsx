/**
 * 路径 A：通用假设推演工作表（/decisions/worksheets/:worksheetId）。
 *
 * 先定目标（越大越好 / 越小越好 + 多目标权重）与硬约束，再比较行动方案：
 * - 强制区隔「实测」与「假设」参数，未参与公式计算的实测数据单独列示；
 * - 实时滑块联动同步重算（支持切换排名方式、调节目标权重与方向）；
 * - 展示按量纲自动挂载的合理性提示、方向敏感龙卷风图、方案间胜负翻转临界点与决定性假设；
 * - 构建者可将验证后的工作表（含目标与硬约束）一键升级为受管 `DecisionModel` 草稿。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowLeft,
  ArrowUpRight,
  FlaskConical,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Square,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  CausalGrade,
  ContextMetricItem,
  ExploreResult,
  PlausibilityFinding,
  RankingMode,
  Worksheet,
  WorksheetObjective,
  WorksheetParameter,
} from '../../api/decisions'
import { PageHeader, Spinner, toast } from '../../components/ui'
import { PilotExperimentCard } from '../../decision/components/PilotExperimentCard'
import { TornadoChart } from '../../decision/components/TornadoChart'
import { WorksheetBuildFailedCard } from '../../decision/components/WorksheetBuildFailedCard'
import { WorksheetObjectivesPanel } from '../../decision/components/WorksheetObjectivesPanel'
import { WorksheetOptionCards } from '../../decision/components/WorksheetOptionCards'
import { WorksheetParamsSection } from '../../decision/components/WorksheetParamsSection'
import { WorksheetPromoteDrawer } from '../../decision/components/WorksheetPromoteDrawer'
import { WorksheetSimulationPanel } from '../../decision/components/WorksheetSimulationPanel'
import { useWorksheetJob } from '../../decision/useWorksheetJob'
import { useAtLeast } from '../../store/auth'

const RULE_PACK_LABELS: Record<string, string> = {
  general: '通用边界',
  capacity: '产能负荷',
  conservation: '守恒校核',
  economics: '经济学检查',
  custom: '自定义规则',
}

export function WorksheetView() {
  const { worksheetId } = useParams<{ worksheetId: string }>()
  const navigate = useNavigate()
  const isBuilder = useAtLeast('builder')

  const [worksheet, setWorksheet] = useState<Worksheet | null>(null)
  const [evaluation, setEvaluation] = useState<ExploreResult | null>(null)
  const [values, setValues] = useState<Record<string, number>>({})
  const [paramGrades, setParamGrades] = useState<Record<string, CausalGrade>>({})
  const [paramEvidenceSources, setParamEvidenceSources] = useState<Record<string, string>>({})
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
    const initGrades: Record<string, CausalGrade> = {}
    const initSources: Record<string, string> = {}
    for (const p of ws.parameters) {
      initVals[p.key] = p.value
      initGrades[p.key] = p.evidence_grade ?? (p.provenance === 'measured' ? 'deterministic_formula' : 'explicit_assumption')
      initSources[p.key] = p.evidence_source ?? ''
    }
    setValues(initVals)
    setParamGrades(initGrades)
    setParamEvidenceSources(initSources)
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

  const {
    activeJob: rebuildJob,
    running: rebuilding,
    submitRebuild,
    cancelActiveJob: cancelRebuildJob,
  } = useWorksheetJob({
    dedupeKey: worksheetId ? `decision_ws_rebuild:${worksheetId}` : null,
    attachEnabled: Boolean(worksheetId),
    onSucceeded: (payload) => {
      if (payload?.worksheet && payload?.evaluation) {
        setWorksheet(payload.worksheet)
        setEvaluation(payload.evaluation)
        syncLocalStateFromWorksheet(payload.worksheet, payload.evaluation)
        if (payload.worksheet.build_status === 'failed') {
          toast.info('重新建模仍未成功，请查看下方原因')
        } else {
          toast.ok('工作表重新建模已完成')
        }
      } else {
        void loadWorksheet()
      }
    },
    onError: (err) => toast.error(err),
  })

  const handleRebuild = useCallback(() => {
    if (!worksheetId) return
    void submitRebuild(worksheetId, { use_llm: true })
  }, [submitRebuild, worksheetId])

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
    const paramsDirty = worksheet.parameters.some(
      (p) =>
        Math.abs((values[p.key] ?? p.value) - p.value) > 1e-9 ||
        (paramGrades[p.key] ?? p.evidence_grade ?? 'explicit_assumption') !== (p.evidence_grade ?? 'explicit_assumption') ||
        (paramEvidenceSources[p.key] ?? p.evidence_source ?? '') !== (p.evidence_source ?? ''),
    )
    const modeDirty = (worksheet.ranking_mode || 'weighted') !== rankingMode
    const objsDirty = baseObjectives.some(
      (o) =>
        Math.abs((objWeights[o.key] ?? o.weight) - o.weight) > 1e-6 ||
        (objDirections[o.key] ?? o.direction) !== o.direction,
    )
    return paramsDirty || modeDirty || objsDirty
  }, [baseObjectives, objDirections, objWeights, paramEvidenceSources, paramGrades, rankingMode, values, worksheet])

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
        const nextSrc = (paramEvidenceSources[p.key] ?? p.evidence_source ?? '').trim()
        const nextGrade = paramGrades[p.key] ?? p.evidence_grade ?? (p.provenance === 'measured' ? 'deterministic_formula' : 'explicit_assumption')
        return {
          ...p,
          value: cur,
          provenance: changed && p.provenance === 'measured' ? 'assumption' : p.provenance,
          source: changed ? '用户填写' : p.source,
          evidence_grade: nextGrade,
          evidence_source: nextSrc || null,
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

  const isFailed = worksheet.build_status === 'failed'
  const isTemplateMode = Boolean(worksheet.template_mode || evaluation.template_mode)
  const canPromote = isBuilder && !isFailed && !isTemplateMode
  const evalObjectives = evaluation.objectives?.length ? evaluation.objectives : baseObjectives
  const isMultiObjective = evalObjectives.length >= 2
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
            {canPromote && (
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
          {isFailed ? (
            <WorksheetBuildFailedCard
              worksheet={worksheet}
              isBuilder={isBuilder}
              rebuilding={rebuilding}
              activeJob={rebuildJob}
              onRebuild={handleRebuild}
              onCancelRebuild={() => void cancelRebuildJob()}
            />
          ) : (
            <>
          {isTemplateMode && (
            <div
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2.5 text-xs"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-waiting) 55%, var(--border))',
                background: 'var(--st-waiting-soft)',
              }}
              data-template-mode-banner=""
            >
              <div className="flex items-start gap-2 min-w-0">
                <AlertTriangle size={14} className="mt-0.5 shrink-0" style={{ color: 'var(--st-waiting)' }} aria-hidden />
                <div className="space-y-0.5">
                  <div className="font-semibold text-fg">通用示例框架（仅作离线演示参考）</div>
                  <div className="text-2xs text-dim">
                    这是通用示例框架，方案和数值都不是从你的问题推导出来的，请替换参数或配置模型后重新建模。示例框架不输出「当前领先」，也不可直接升级为受管模型。
                  </div>
                </div>
              </div>
              <button
                type="button"
                className="btn btn-xs btn-primary shrink-0"
                disabled={rebuilding}
                onClick={handleRebuild}
                data-worksheet-rebuild=""
              >
                {rebuilding ? <Spinner size={11} /> : <RefreshCw size={11} aria-hidden />}
                {rebuilding ? '重新建模中…' : '重新建模'}
              </button>
            </div>
          )}

          {rebuilding && (
            <div
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-3 py-2 text-xs"
              data-worksheet-job-banner=""
            >
              <div className="flex items-center gap-2">
                <Spinner size={13} />
                <span className="font-medium text-fg">{rebuildJob?.phase || '正在后台重新建模…'}</span>
                {rebuildJob && (
                  <span className="tnum rounded bg-[var(--st-running-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-running)]">
                    {rebuildJob.progress_pct}%
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2 text-2xs text-faint">
                <span>后台独立执行，切页不中断</span>
                {rebuildJob && (
                  <button type="button" className="btn btn-xs btn-ghost" onClick={() => void cancelRebuildJob()}>
                    <Square size={10} aria-hidden /> 取消
                  </button>
                )}
              </div>
            </div>
          )}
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
              <span>
                {isTemplateMode
                  ? '通用示例框架（离线模板）'
                  : worksheet.generated_by === 'llm'
                    ? '模型辅助建模（经 AST 与量纲校验）'
                    : '确定性结构化模型'}
              </span>
            </div>
          </div>

          <WorksheetObjectivesPanel
            objectives={evalObjectives}
            hardConstraints={worksheet.hard_constraints ?? []}
            objWeights={objWeights}
            objDirections={objDirections}
            rankingMode={rankingMode}
            onRankingModeChange={handleRankingModeChange}
            onWeightChange={handleObjectiveWeightChange}
            onDirectionToggle={handleObjectiveDirectionToggle}
          />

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
                    {item.correlation_warning && (
                      <div className="font-medium" style={{ color: 'var(--st-waiting)' }} data-correlation-warning="">
                        {item.correlation_warning}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </section>
          )}

          <WorksheetOptionCards
            worksheet={worksheet}
            evaluation={evaluation}
            outcomeSpec={outcomeSpec}
            rankingMode={rankingMode}
            isMultiObjective={isMultiObjective}
          />

          <WorksheetParamsSection
            activeParams={activeParams}
            unusedMeasured={unusedMeasured}
            values={values}
            paramGrades={paramGrades}
            paramEvidenceSources={paramEvidenceSources}
            isDirty={isDirty}
            saving={saving}
            onParamChange={handleParamChange}
            onParamGradeChange={(k, g) => setParamGrades((prev) => ({ ...prev, [k]: g }))}
            onParamEvidenceSourceChange={(k, s) => setParamEvidenceSources((prev) => ({ ...prev, [k]: s }))}
            onReset={handleReset}
            onSave={() => void handleSave()}
          />

          <WorksheetSimulationPanel
            worksheet={worksheet}
            values={values}
            rankingMode={rankingMode}
            objWeights={objWeights}
            objDirections={objDirections}
            outcomeSpec={outcomeSpec}
          />

          <PilotExperimentCard
            worksheet={worksheet}
            onPilotCompleted={(res) => {
              setWorksheet(res.worksheet)
              setEvaluation(res.evaluation)
              syncLocalStateFromWorksheet(res.worksheet, res.evaluation)
            }}
          />

          {/* 龙卷风敏感性 + 胜负翻转与盈亏平衡临界点 */}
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

          {promoteOpen && canPromote && (
            <WorksheetPromoteDrawer
              worksheetId={worksheet.worksheet_id}
              parameters={worksheet.parameters}
              catalogMetrics={catalogMetrics}
              title={promoteTitle}
              onTitleChange={setPromoteTitle}
              industry={promoteIndustry}
              onIndustryChange={setPromoteIndustry}
              approver={promoteApprover}
              onApproverChange={setPromoteApprover}
              constraints={promoteConstraints}
              onConstraintsChange={setPromoteConstraints}
              bindings={promoteBindings}
              onBindingChange={(k, v) => setPromoteBindings((prev) => ({ ...prev, [k]: v }))}
              promoting={promoting}
              onSubmit={(e) => void handlePromoteSubmit(e)}
              onCancel={() => setPromoteOpen(false)}
            />
          )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
