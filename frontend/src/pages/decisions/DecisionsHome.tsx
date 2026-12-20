/**
 * 企业决策智能主页与统一入口（/decisions 与 /decisions/new）。
 *
 * 严格遵循两条诚实路径与四种问题形态分流：
 * 1. 统一入口框调用 `POST /api/decisions/intake`：
 *    - `realtime_control` / `diagnostic` / `not_decision` / 无求解器的 `combinatorial` → 由 `IntakeNotices` 呈现诚实分流卡片；
 *    - `tradeoff` 且命中已发布模型 → 打开 `GovernedRunnerPanel` 受管评估表单并预填；
 *    - `open_goal` 或未命中受管模型 → 自动建立路径 A 假设推演工作表并跳转 `/decisions/worksheets/:id`。
 * 2. 路径 B 评估通过 `useDecisionJob` 复用主平台后台作业队列，切页或刷新不中断。
 * 3. 实验性能力（占坑、触发器、校准）仅在服务端显式开启 `experimental_enabled` 时才显示。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import {
  ArrowRight,
  BarChart3,
  BookOpen,
  Compass,
  FlaskConical,
  Inbox,
  Layers,
  Scale,
  Sparkles,
  Square,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  AutonomyLevel,
  DecisionContextResponse,
  DecisionModel,
  DecisionRecord,
  FactSourceKind,
  IntakeResult,
  Worksheet,
} from '../../api/decisions'
import { EmptyState, PageHeader, Spinner, toast } from '../../components/ui'
import {
  GovernedRunnerPanel,
  allowedAutonomyLevels,
  buildInitialFactSources,
  buildInitialFactValues,
  buildInitialPolicyValues,
  isPercentInputField,
  toPercentDisplay,
} from '../../decision/components/GovernedRunnerPanel'
import { IntakeNotices } from '../../decision/components/IntakeNotices'
import { APPROVAL_STATUS_META, DECISION_STATUS_META } from '../../decision/components/format'
import { useDecisionJob } from '../../decision/useDecisionJob'
import { useWorksheetJob } from '../../decision/useWorksheetJob'
import { formatDateTime } from '../../lib/format'
import { useAtLeast } from '../../store/auth'

export function DecisionsHome() {
  const location = useLocation()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const isBuilder = useAtLeast('builder')

  const [problemInput, setProblemInput] = useState('')
  const [intakeBusy, setIntakeBusy] = useState(false)
  const [intakeResult, setIntakeResult] = useState<IntakeResult | null>(null)
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null)

  const [models, setModels] = useState<DecisionModel[]>([])
  const [worksheets, setWorksheets] = useState<Worksheet[]>([])
  const [records, setRecords] = useState<DecisionRecord[]>([])
  const [ctxInfo, setCtxInfo] = useState<DecisionContextResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [industryFilter, setIndustryFilter] = useState<string>('全部')

  // 路径 B：选中模型后的受管评估表单状态
  const [selectedModelId, setSelectedModelId] = useState<string | null>(null)
  const [triggerText, setTriggerText] = useState('')
  const [autonomy, setAutonomy] = useState<AutonomyLevel>('L2')
  const [factInputs, setFactInputs] = useState<Record<string, string>>({})
  const [factSources, setFactSources] = useState<Record<string, FactSourceKind>>({})
  const [turnPrefillBusy, setTurnPrefillBusy] = useState(false)
  const [turnMissingKeys, setTurnMissingKeys] = useState<string[]>([])
  const [policyInputs, setPolicyInputs] = useState<Record<string, string>>({})

  // 实验性面板（仅在 experimental_enabled 为真时按需拉取）
  const [expOpen, setExpOpen] = useState(false)
  const [expSummary, setExpSummary] = useState<{ reservations: number; triggers: number } | null>(null)

  const autoIntakeRanRef = useRef(false)
  const wsNavReplaceRef = useRef(false)

  const loadWorkspaceData = useCallback(async () => {
    setLoading(true)
    try {
      const [mRes, wRes, rRes, cRes] = await Promise.all([
        api.decisions.listModels({ status: 'published' }),
        api.decisions.listWorksheets(12),
        api.decisions.list({ limit: 12 }),
        api.decisions.context(),
      ])
      setModels(mRes.models ?? [])
      setWorksheets(wRes.worksheets ?? [])
      setRecords(rRes.decisions ?? [])
      setCtxInfo(cRes)
    } catch (err) {
      toast.error(err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadWorkspaceData()
  }, [loadWorkspaceData])

  const selectedModel = useMemo(
    () => models.find((m) => m.model_id === selectedModelId) ?? null,
    [models, selectedModelId],
  )

  const prefillRunnerFromTurn = useCallback(async (model: DecisionModel, turnId: string) => {
    setTurnPrefillBusy(true)
    try {
      const res = await api.decisions.prefillTurn({ model_id: model.model_id, turn_id: turnId, use_llm: true })
      const nextInputs: Record<string, string> = {}
      const nextSources: Record<string, FactSourceKind> = {}
      for (const f of model.facts ?? []) {
        if (f.key in (res.facts ?? {})) {
          const val = res.facts[f.key]
          nextInputs[f.key] = f.value_type === 'table'
            ? JSON.stringify(val)
            : isPercentInputField(f) && typeof val === 'number'
              ? toPercentDisplay(val)
              : String(val)
          nextSources[f.key] = 'turn'
        } else if (f.binding) {
          nextInputs[f.key] = ''
          nextSources[f.key] = 'bound'
        } else {
          // 问数带入模式：映射不上的必填项留空待补充，绝不静默填示例值
          nextInputs[f.key] = f.value_type === 'table' ? '[]' : ''
          nextSources[f.key] = 'user_entered'
        }
      }
      setFactInputs(nextInputs)
      setFactSources(nextSources)
      setTurnMissingKeys(res.missing_keys ?? [])
    } catch (err) {
      toast.error(err)
    } finally {
      setTurnPrefillBusy(false)
    }
  }, [])

  const openModelRunner = useCallback(
    (model: DecisionModel, prefillTrigger?: string, turnIdOverride?: string | null) => {
      setSelectedModelId(model.model_id)
      setPolicyInputs(buildInitialPolicyValues(model))
      const allowed = allowedAutonomyLevels(model)
      const pref = model.default_autonomy || 'L2'
      setAutonomy(allowed.includes(pref) ? pref : (allowed[allowed.length - 1] ?? 'L2'))
      setTriggerText(prefillTrigger || model.title)
      const effTurn = turnIdOverride ?? activeTurnId
      if (effTurn) {
        setFactInputs({})
        setFactSources({})
        setTurnMissingKeys([])
        void prefillRunnerFromTurn(model, effTurn)
      } else {
        setFactInputs(buildInitialFactValues(model))
        setFactSources(buildInitialFactSources(model))
        setTurnMissingKeys([])
      }
    },
    [activeTurnId, prefillRunnerFromTurn],
  )

  // 支持从模型库或问数通过 ?model=xxx(&turn=yyy) 直接打开评估表单
  useEffect(() => {
    const reqModel = searchParams.get('model')
    const reqTurn = searchParams.get('turn') || searchParams.get('turnId')
    if (reqModel && models.length > 0 && selectedModelId !== reqModel) {
      const found = models.find((m) => m.model_id === reqModel)
      if (found) {
        if (reqTurn) setActiveTurnId(reqTurn)
        openModelRunner(found, searchParams.get('q') || undefined, reqTurn)
      }
    }
  }, [models, openModelRunner, searchParams, selectedModelId])

  const { activeJob, running: evalRunning, submitEvaluation, cancelActiveJob } = useDecisionJob({
    onSucceeded: (output) => {
      if (output?.decision_id) {
        toast.ok('受管决策评估已完成')
        navigate(`/decisions/${encodeURIComponent(output.decision_id)}`)
      } else {
        void loadWorkspaceData()
      }
    },
    onError: (err) => toast.error(err),
  })

  const {
    activeJob: wsActiveJob,
    running: wsJobRunning,
    submitCreate: submitWorksheetBuild,
    cancelActiveJob: cancelWorksheetJob,
  } = useWorksheetJob({
    onSucceeded: (payload) => {
      const wsId = payload?.worksheet?.worksheet_id
      if (wsId) {
        navigate(`/decisions/worksheets/${encodeURIComponent(wsId)}`, { replace: wsNavReplaceRef.current })
      } else {
        void loadWorkspaceData()
      }
    },
    onError: (err) => toast.error(err),
  })

  const openWorksheetNow = useCallback(
    async (
      problem: string,
      turnId?: string | null,
      replace = false,
      degradedFromCombinatorial = false,
    ) => {
      wsNavReplaceRef.current = replace
      if (turnId) setActiveTurnId(turnId)
      await submitWorksheetBuild({
        problem: problem.trim(),
        turn_id: turnId || undefined,
        use_llm: true,
        degraded_from_combinatorial: degradedFromCombinatorial,
      })
    },
    [submitWorksheetBuild],
  )

  const runIntakeAndRoute = useCallback(
    async (rawProblem: string, turnId?: string | null, replaceOnNav = false) => {
      const clean = rawProblem.trim()
      if (!clean && !turnId) {
        toast.info('请输入您的业务问题或待权衡的行动方向')
        return
      }
      setIntakeBusy(true)
      setIntakeResult(null)
      setActiveTurnId(turnId ?? null)
      let shouldBuildWorksheet = false
      let worksheetProblem = clean
      try {
        const res = await api.decisions.intake({
          problem: clean,
          turn_id: turnId || undefined,
          use_llm: true,
        })
        setIntakeResult(res)
        if (
          res.intent === 'not_decision' ||
          res.problem_shape === 'diagnostic' ||
          res.problem_shape === 'realtime_control'
        ) {
          return
        }
        if (res.problem_shape === 'combinatorial' && res.solver_available === false) {
          return
        }
        if (res.intent === 'tradeoff' && res.matched_model_id) {
          const localMatch = models.find((m) => m.model_id === res.matched_model_id)
          if (localMatch) {
            openModelRunner(localMatch, res.refined_problem || clean, turnId)
            return
          }
          try {
            const fetched = await api.decisions.getModel(res.matched_model_id)
            if (fetched.model) {
              setModels((prev) =>
                prev.some((x) => x.model_id === fetched.model.model_id) ? prev : [fetched.model, ...prev],
              )
              openModelRunner(fetched.model, res.refined_problem || clean, turnId)
              return
            }
          } catch {
            /* 若模型加载失败则平滑退回假设推演工作表 */
          }
        }
        shouldBuildWorksheet = true
        worksheetProblem = clean || res.refined_problem
      } catch (err) {
        toast.error(err)
      } finally {
        setIntakeBusy(false)
      }
      if (shouldBuildWorksheet) {
        await openWorksheetNow(worksheetProblem, turnId, replaceOnNav, false)
      }
    },
    [models, openModelRunner, openWorksheetNow],
  )

  // 从「问数据」经 /decisions/new?turn=... 进入：命中受管模型直接带入本轮实测，否则进假设推演工作表
  useEffect(() => {
    const isNewEntry = location.pathname === '/decisions/new'
    const turnId = searchParams.get('turn') || searchParams.get('turnId')
    const reqModel = searchParams.get('model')
    const q = searchParams.get('q') || searchParams.get('trigger') || ''
    if (!autoIntakeRanRef.current && !reqModel && (isNewEntry || turnId)) {
      autoIntakeRanRef.current = true
      if (q) setProblemInput(q)
      if (turnId) setActiveTurnId(turnId)
      if (turnId && !q) {
        void openWorksheetNow(q, turnId, isNewEntry)
      } else {
        void runIntakeAndRoute(q, turnId, isNewEntry)
      }
    }
  }, [location.pathname, openWorksheetNow, runIntakeAndRoute, searchParams])

  const handleRunGovernedEval = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!selectedModel) return
    const facts: Record<string, unknown> = {}
    const submittedSources: Record<string, FactSourceKind> = {}
    for (const f of selectedModel.facts ?? []) {
      const raw = (factInputs[f.key] ?? '').trim()
      if (!raw) continue
      if (f.value_type === 'table') {
        try {
          facts[f.key] = JSON.parse(raw)
        } catch {
          facts[f.key] = raw
        }
        submittedSources[f.key] = factSources[f.key] ?? 'user_entered'
      } else if (f.value_type === 'string') {
        facts[f.key] = raw
        submittedSources[f.key] = factSources[f.key] ?? 'user_entered'
      } else {
        const num = Number(raw)
        if (!Number.isNaN(num)) {
          facts[f.key] = isPercentInputField(f) ? num / 100 : num
          submittedSources[f.key] = factSources[f.key] ?? 'user_entered'
        }
      }
    }
    const policy: Record<string, number> = {}
    for (const p of selectedModel.policy_defs ?? []) {
      const raw = (policyInputs[p.key] ?? '').trim()
      if (!raw) continue
      const num = Number(raw)
      if (!Number.isNaN(num)) {
        policy[p.key] = isPercentInputField(p) ? num / 100 : num
      }
    }
    await submitEvaluation({
      method_id: selectedModel.model_id,
      decision_domain: selectedModel.decision_domain,
      autonomy_level: autonomy,
      trigger_event: triggerText.trim() || selectedModel.title,
      turn_id: activeTurnId || undefined,
      facts,
      fact_sources: submittedSources,
      policy,
    })
  }

  const industries = useMemo(() => {
    const set = new Set<string>()
    for (const m of models) {
      if (m.industry) set.add(m.industry)
    }
    return ['全部', ...Array.from(set)]
  }, [models])

  const filteredModels = useMemo(
    () => (industryFilter === '全部' ? models : models.filter((m) => m.industry === industryFilter)),
    [industryFilter, models],
  )

  const loadExperimentalSummary = async () => {
    setExpOpen((v) => !v)
    if (expSummary) return
    try {
      const [resv, trig] = await Promise.all([
        api.decisions.experimental.listReservations(),
        api.decisions.experimental.listTriggers(),
      ])
      setExpSummary({ reservations: resv.count ?? 0, triggers: trig.count ?? 0 })
    } catch {
      setExpSummary({ reservations: 0, triggers: 0 })
    }
  }

  return (
    <div className="flex h-full flex-col" data-decisions-home="">
      <PageHeader
        icon={<Scale size={14} />}
        title="企业决策"
        subtitle="开放式问题进入假设推演工作表，明确权衡走受管决策模型与待办收件箱审批"
        actions={
          isBuilder ? (
            <Link to="/decisions/models" className="btn btn-sm" data-open-model-library="">
              <Layers size={12} aria-hidden /> 受管模型库
            </Link>
          ) : undefined
        }
      />

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-5xl space-y-5 p-4">
          {/* 顶部三视角快捷切换（管理概览 / 探索推演 / 我的待办） */}
          <nav
            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-panel px-3 py-2"
            aria-label="决策视角切换"
            data-decision-role-switcher=""
          >
            <div className="flex flex-wrap items-center gap-1.5">
              <Link to="/decisions/overview" className="btn btn-xs btn-ghost" data-role-pill="overview">
                <BarChart3 size={12} aria-hidden /> 管理概览
              </Link>
              <Link to="/decisions" className="btn btn-xs btn-primary" data-role-pill="explore">
                <Compass size={12} aria-hidden /> 探索推演
              </Link>
              <Link to="/apps?tab=inbox" className="btn btn-xs btn-ghost" data-role-pill="inbox">
                <Inbox size={12} aria-hidden /> 我的待办
              </Link>
            </div>
            <span className="text-2xs text-faint">视图切换 · 共用同一套账号权限与数据隔离</span>
          </nav>

          {/* 1. 统一入口输入栏 */}
          <section className="rounded-lg border bg-panel p-4 space-y-3" data-decision-intake-card="">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-sm font-semibold text-fg">
                <Compass size={15} className="text-[var(--accent)]" aria-hidden />
                <span>描述你想解决的业务问题或待权衡方案</span>
              </div>
              <span className="text-2xs text-faint">
                探索目标自动生成假设推演工作表 · 命中受管模型直接发起确定性评估
              </span>
            </div>

            <form
              className="flex flex-col gap-2 sm:flex-row"
              onSubmit={(e) => {
                e.preventDefault()
                void runIntakeAndRoute(problemInput, activeTurnId)
              }}
            >
              <input
                type="text"
                className="field flex-1 text-sm"
                placeholder="例如：B 线下周产能缺口 600 件：加班、外协还是延期？或：如何提升客流量？"
                value={problemInput}
                onChange={(e) => setProblemInput(e.target.value)}
                disabled={intakeBusy || wsJobRunning}
                data-intake-input=""
              />
              <button
                type="submit"
                className="btn btn-primary btn-sm shrink-0"
                disabled={intakeBusy || wsJobRunning}
                data-intake-submit=""
              >
                {intakeBusy || wsJobRunning ? <Spinner size={12} /> : <Sparkles size={13} aria-hidden />}
                {intakeBusy ? '正在分流分析…' : wsJobRunning ? '正在后台建模…' : '开始分析'}
              </button>
            </form>

            {wsJobRunning && (
              <div
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-3 py-2 text-xs"
                data-worksheet-job-banner=""
              >
                <div className="flex items-center gap-2">
                  <Spinner size={13} />
                  <span className="font-medium text-fg">
                    {wsActiveJob?.phase ||
                      (activeTurnId ? '正在提取本轮问数实测数据并生成假设推演工作表…' : '正在后台构建假设推演工作表…')}
                  </span>
                  {wsActiveJob && (
                    <span className="tnum rounded bg-[var(--st-running-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-running)]">
                      {wsActiveJob.progress_pct}%
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-2 text-2xs text-faint">
                  <span>后台独立执行，切页不中断</span>
                  {wsActiveJob && (
                    <button type="button" className="btn btn-xs btn-ghost" onClick={() => void cancelWorksheetJob()}>
                      <Square size={10} aria-hidden /> 取消
                    </button>
                  )}
                </div>
              </div>
            )}

            <IntakeNotices
              intakeResult={intakeResult}
              problemInput={problemInput}
              activeTurnId={activeTurnId}
              intakeBusy={intakeBusy || wsJobRunning}
              isBuilder={isBuilder}
              onClose={() => setIntakeResult(null)}
              onPickSuggestion={(sug) => {
                setProblemInput(sug)
                void runIntakeAndRoute(sug, activeTurnId)
              }}
              onOpenWorksheet={(p, tid, rep, deg) => void openWorksheetNow(p, tid, rep, deg)}
            />

            {evalRunning && activeJob && (
              <div
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-3 py-2 text-xs"
                data-decision-job-banner=""
              >
                <div className="flex items-center gap-2">
                  <Spinner size={13} />
                  <span className="font-medium text-fg">{activeJob.phase || '正在后台执行受管决策评估…'}</span>
                  <span className="tnum rounded bg-[var(--st-running-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-running)]">
                    {activeJob.progress_pct}%
                  </span>
                </div>
                <div className="flex items-center gap-2 text-2xs text-faint">
                  <span>后台独立执行，切页不中断</span>
                  <button type="button" className="btn btn-xs btn-ghost" onClick={() => void cancelActiveJob()}>
                    <Square size={10} aria-hidden /> 取消
                  </button>
                </div>
              </div>
            )}
          </section>

          {/* 2. 路径 B：已选受管模型评估表单 */}
          {selectedModel && (
            <GovernedRunnerPanel
              model={selectedModel}
              triggerText={triggerText}
              onTriggerChange={setTriggerText}
              autonomy={autonomy}
              onAutonomyChange={setAutonomy}
              factInputs={factInputs}
              factSources={factSources}
              availableTables={ctxInfo?.tables ?? []}
              activeTurnId={activeTurnId}
              turnPrefillBusy={turnPrefillBusy}
              turnMissingKeys={turnMissingKeys}
              onPrefillFromTurn={
                activeTurnId ? () => prefillRunnerFromTurn(selectedModel, activeTurnId) : undefined
              }
              onFactChange={(k, v, src) => {
                setFactInputs((prev) => ({ ...prev, [k]: v }))
                setFactSources((prev) => ({ ...prev, [k]: src ?? 'user_entered' }))
              }}
              policyInputs={policyInputs}
              onPolicyChange={(k, v) => setPolicyInputs((prev) => ({ ...prev, [k]: v }))}
              evalRunning={evalRunning}
              uncoveredActions={
                intakeResult?.matched_model_id === selectedModel.model_id ? (intakeResult.uncovered_actions ?? []) : []
              }
              onSwitchToWorksheet={() => {
                const targetProblem = problemInput.trim() || triggerText.trim() || selectedModel.title
                setSelectedModelId(null)
                void openWorksheetNow(targetProblem, activeTurnId, false, false)
              }}
              onSubmit={(e) => void handleRunGovernedEval(e)}
              onClose={() => {
                setSelectedModelId(null)
                if (searchParams.has('model')) {
                  const next = new URLSearchParams(searchParams)
                  next.delete('model')
                  setSearchParams(next, { replace: true })
                }
              }}
            />
          )}

          {/* 3. 最近假设推演工作表 与 最近受管决策记录 */}
          <div className="grid gap-4 lg:grid-cols-2">
            <section className="rounded-lg border bg-panel p-3.5 space-y-2.5" data-recent-worksheets="">
              <div className="flex items-center justify-between">
                <h2 className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                  <FlaskConical size={13} className="text-[var(--accent)]" aria-hidden />
                  最近假设推演工作表（探索路径）
                </h2>
                <span className="text-2xs text-faint">{worksheets.length} 份</span>
              </div>

              {loading ? (
                <div className="flex items-center gap-2 py-4 text-xs text-faint">
                  <Spinner size={12} /> 正在载入…
                </div>
              ) : worksheets.length === 0 ? (
                <EmptyState
                  icon={<FlaskConical size={22} />}
                  title="尚无假设推演工作表"
                  body="在上方输入开放式目标（如产线产能权衡或提升客流量），即可立刻生成假设推演工作表。"
                />
              ) : (
                <ul className="divide-y">
                  {worksheets.slice(0, 6).map((ws) => (
                    <li key={ws.worksheet_id} className="py-2 first:pt-0 last:pb-0">
                      <Link
                        to={`/decisions/worksheets/${encodeURIComponent(ws.worksheet_id)}`}
                        className="group flex items-start justify-between gap-2 rounded p-1.5 hover:bg-hover"
                      >
                        <div className="min-w-0 space-y-0.5">
                          <div className="truncate text-xs font-medium text-fg group-hover:text-[var(--accent)]">
                            {ws.problem}
                          </div>
                          <div className="flex flex-wrap items-center gap-1.5 text-2xs text-faint">
                            {ws.build_status === 'failed' ? (
                              <span
                                className="rounded px-1.5 py-0.5 font-medium"
                                style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                                data-worksheet-status="failed"
                              >
                                建模未成功
                              </span>
                            ) : (
                              <>
                                <span>{ws.parameters?.length ?? 0} 个参数</span>
                                <span>·</span>
                                <span>{ws.options?.length ?? 0} 个方案</span>
                                {ws.template_mode && (
                                  <span
                                    className="rounded px-1.5 py-0.5 font-medium"
                                    style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
                                    data-worksheet-status="template"
                                  >
                                    示例框架
                                  </span>
                                )}
                              </>
                            )}
                            {ws.promoted_model_id && (
                              <span className="rounded bg-[var(--st-done-soft)] px-1 text-[var(--st-done)]">
                                已升级模型
                              </span>
                            )}
                          </div>
                        </div>
                        <span className="shrink-0 text-2xs text-faint">
                          {formatDateTime(ws.updated_at || ws.created_at)}
                        </span>
                      </Link>
                    </li>
                  ))}
                </ul>
              )}
            </section>

            <section className="rounded-lg border bg-panel p-3.5 space-y-2.5" data-recent-decisions="">
              <div className="flex items-center justify-between">
                <h2 className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                  <Scale size={13} className="text-[var(--accent)]" aria-hidden />
                  最近受管决策记录（审批闭环）
                </h2>
                <Link to="/apps?tab=inbox" className="text-2xs text-[var(--accent)] hover:underline">
                  待办收件箱 →
                </Link>
              </div>

              {loading ? (
                <div className="flex items-center gap-2 py-4 text-xs text-faint">
                  <Spinner size={12} /> 正在载入…
                </div>
              ) : records.length === 0 ? (
                <EmptyState
                  icon={<Scale size={22} />}
                  title="尚无受管决策评估记录"
                  body="从下方选择任一已发布受管模型即可发起确定性评估与审批闭环。"
                />
              ) : (
                <ul className="divide-y">
                  {records.slice(0, 6).map((rec) => {
                    const st = DECISION_STATUS_META[rec.status] ?? DECISION_STATUS_META.RECOMMENDED
                    const ap =
                      APPROVAL_STATUS_META[(rec.approval_status as keyof typeof APPROVAL_STATUS_META) || 'not_submitted']
                      ?? APPROVAL_STATUS_META.not_submitted
                    return (
                      <li key={rec.decision_id} className="py-2 first:pt-0 last:pb-0">
                        <Link
                          to={`/decisions/${encodeURIComponent(rec.decision_id)}`}
                          className="group flex items-start justify-between gap-2 rounded p-1.5 hover:bg-hover"
                        >
                          <div className="min-w-0 space-y-1">
                            <div className="truncate text-xs font-medium text-fg group-hover:text-[var(--accent)]">
                              {rec.trigger_event || rec.model_id || rec.decision_id}
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5 text-2xs">
                              <span
                                className="rounded px-1.5 py-0.5 font-medium"
                                style={{ color: st.color, background: st.bg }}
                              >
                                {st.label}
                              </span>
                              <span
                                className="rounded px-1.5 py-0.5"
                                style={{ color: ap.color, background: ap.bg }}
                              >
                                {ap.label}
                              </span>
                              <span className="mono text-faint">{rec.autonomy_level}</span>
                            </div>
                          </div>
                          <span className="shrink-0 text-2xs text-faint">
                            {formatDateTime(rec.created_at)}
                          </span>
                        </Link>
                      </li>
                    )
                  })}
                </ul>
              )}
            </section>
          </div>

          {/* 4. 已发布受管决策模型目录 */}
          <section className="rounded-lg border bg-panel p-4 space-y-3" data-published-models="">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                <BookOpen size={14} className="text-[var(--accent)]" aria-hidden />
                <span>已发布受管决策模型</span>
                <span className="text-faint font-normal">（{filteredModels.length} 个可用）</span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {industries.map((ind) => (
                  <button
                    key={ind}
                    type="button"
                    className={`btn btn-xs ${industryFilter === ind ? 'btn-primary' : 'btn-ghost'}`}
                    onClick={() => setIndustryFilter(ind)}
                  >
                    {ind}
                  </button>
                ))}
              </div>
            </div>

            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {filteredModels.map((m) => (
                <div
                  key={`${m.model_id}@${m.version}`}
                  className="flex flex-col justify-between gap-2.5 rounded-lg border bg-bg p-3 hover:border-[var(--accent)]/60"
                  data-published-model-card={m.model_id}
                >
                  <div className="space-y-1.5">
                    <div className="flex items-start justify-between gap-2">
                      <div className="text-xs font-semibold text-fg">{m.title}</div>
                      <span className="chip shrink-0">{m.industry}</span>
                    </div>
                    <p className="line-clamp-2 text-2xs leading-relaxed text-dim">
                      {m.description || '确定性受管决策模型'}
                    </p>
                    <div className="flex flex-wrap items-center gap-1.5 text-2xs text-faint">
                      <span>{m.compute === 'solver' ? 'Python 求解器' : 'AST 公式引擎'}</span>
                      <span>·</span>
                      <span>
                        {m.simulation && m.simulation.distributions.length > 0
                          ? `${m.simulation.trials.toLocaleString('zh-CN')} 次声明压测`
                          : '确定性计算'}
                      </span>
                    </div>
                  </div>
                  <div className="flex items-center justify-between pt-1 border-t">
                    <span className="mono text-2xs text-faint">v{m.version}</span>
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      onClick={() => openModelRunner(m)}
                      data-select-model={m.model_id}
                    >
                      发起评估 <ArrowRight size={11} aria-hidden />
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </section>

          {/* 5. 实验性扩展（仅在 AGENTLAB_DECISION_EXPERIMENTAL=1 时渲染） */}
          {ctxInfo?.experimental_enabled && (
            <section className="rounded-lg border border-dashed bg-elev p-3 text-xs" data-experimental-panel="">
              <div className="flex items-center justify-between">
                <span className="font-medium text-dim">实验性扩展（已开启实验标志）</span>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => void loadExperimentalSummary()}>
                  {expOpen ? '收起状态' : '查看资源占坑与触发器状态'}
                </button>
              </div>
              {expOpen && expSummary && (
                <div className="mt-2 flex flex-wrap gap-3 text-2xs text-dim">
                  <span>活跃软占坑：{expSummary.reservations}</span>
                  <span>事件触发器：{expSummary.triggers}</span>
                </div>
              )}
            </section>
          )}
        </div>
      </div>
    </div>
  )
}
