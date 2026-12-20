/**
 * 企业决策智能主页与统一入口（/decisions 与 /decisions/new）。
 *
 * 严格遵循两条诚实路径：
 * 1. 统一入口框调用 `POST /api/decisions/intake`：
 *    - `open_goal` 或未命中受管模型 → 自动建立路径 A 假设推演工作表并跳转 `/decisions/worksheets/:id`；
 *    - `tradeoff` 且命中已发布模型 → 打开路径 B 受管评估表单并预填；
 *    - `not_decision` → 给出平和说明与可点击改写建议（不死拦，仍可选择进入工作表）。
 * 2. 路径 B 评估通过 `useDecisionJob` 复用主平台后台作业队列，切页或刷新不中断。
 * 3. 实验性能力（占坑、触发器、校准）仅在服务端显式开启 `experimental_enabled` 时才显示。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import {
  ArrowRight,
  BookOpen,
  Compass,
  FlaskConical,
  Layers,
  Play,
  Scale,
  Sparkles,
  Square,
  X,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  AutonomyLevel,
  DecisionContextResponse,
  DecisionModel,
  DecisionRecord,
  IntakeResult,
  Worksheet,
} from '../../api/decisions'
import { EmptyState, PageHeader, Spinner, toast } from '../../components/ui'
import {
  APPROVAL_STATUS_META,
  AUTONOMY_META,
  DECISION_STATUS_META,
} from '../../decision/components/format'
import { useDecisionJob } from '../../decision/useDecisionJob'
import { formatDateTime } from '../../lib/format'
import { useAtLeast } from '../../store/auth'

function buildInitialFactValues(model: DecisionModel): Record<string, string> {
  const out: Record<string, string> = {}
  for (const f of model.facts ?? []) {
    if (f.default != null) out[f.key] = String(f.default)
    else out[f.key] = ''
  }
  return out
}

function buildInitialPolicyValues(model: DecisionModel): Record<string, string> {
  const out: Record<string, string> = {}
  for (const p of model.policy_defs ?? []) {
    const val = model.policy?.[p.key] ?? p.default
    out[p.key] = val != null ? String(val) : ''
  }
  return out
}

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
  const [policyInputs, setPolicyInputs] = useState<Record<string, string>>({})

  // 实验性面板（仅在 experimental_enabled 为真时按需拉取）
  const [expOpen, setExpOpen] = useState(false)
  const [expSummary, setExpSummary] = useState<{ reservations: number; triggers: number } | null>(null)

  const autoIntakeRanRef = useRef(false)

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

  const openModelRunner = useCallback(
    (model: DecisionModel, prefillTrigger?: string) => {
      setSelectedModelId(model.model_id)
      setFactInputs(buildInitialFactValues(model))
      setPolicyInputs(buildInitialPolicyValues(model))
      setAutonomy(model.default_autonomy || 'L2')
      setTriggerText(prefillTrigger || model.title)
    },
    [],
  )

  // 支持从模型库通过 ?model=xxx 直接打开评估表单
  useEffect(() => {
    const reqModel = searchParams.get('model')
    if (reqModel && models.length > 0 && selectedModelId !== reqModel) {
      const found = models.find((m) => m.model_id === reqModel)
      if (found) openModelRunner(found, searchParams.get('q') || undefined)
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

  const openWorksheetNow = useCallback(
    async (
      problem: string,
      turnId?: string | null,
      replace = false,
      degradedFromCombinatorial = false,
    ) => {
      setIntakeBusy(true)
      if (turnId) setActiveTurnId(turnId)
      try {
        const res = await api.decisions.createWorksheet({
          problem: problem.trim(),
          turn_id: turnId || undefined,
          use_llm: true,
          degraded_from_combinatorial: degradedFromCombinatorial,
        })
        navigate(`/decisions/worksheets/${encodeURIComponent(res.worksheet.worksheet_id)}`, { replace })
      } catch (err) {
        toast.error(err)
      } finally {
        setIntakeBusy(false)
      }
    },
    [navigate],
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
      try {
        const res = await api.decisions.intake({
          problem: clean,
          turn_id: turnId || undefined,
          use_llm: true,
        })
        setIntakeResult(res)
        // 1. 实时控制 / 诊断归因 / 非决策类 → 展示对应分流卡片
        if (
          res.intent === 'not_decision' ||
          res.problem_shape === 'diagnostic' ||
          res.problem_shape === 'realtime_control'
        ) {
          return
        }
        // 2. 组合优化且无已注册求解器 → 如实告知，不让 LLM 手列 3 个方案冒充全局最优
        if (res.problem_shape === 'combinatorial' && res.solver_available === false) {
          return
        }
        // 3. 命中已发布受管模型 → 路径 B 受管评估表单
        if (res.intent === 'tradeoff' && res.matched_model_id) {
          const localMatch = models.find((m) => m.model_id === res.matched_model_id)
          if (localMatch) {
            openModelRunner(localMatch, res.refined_problem || clean)
            return
          }
          try {
            const fetched = await api.decisions.getModel(res.matched_model_id)
            if (fetched.model) {
              setModels((prev) =>
                prev.some((x) => x.model_id === fetched.model.model_id) ? prev : [fetched.model, ...prev],
              )
              openModelRunner(fetched.model, res.refined_problem || clean)
              return
            }
          } catch {
            /* 若模型加载失败则平滑退回假设推演工作表 */
          }
        }
        // 4. compare_options / open_goal 或未命中受管模型：直接创建路径 A 假设推演工作表
        const wsRes = await api.decisions.createWorksheet({
          problem: res.refined_problem || clean,
          turn_id: turnId || undefined,
          use_llm: true,
        })
        navigate(`/decisions/worksheets/${encodeURIComponent(wsRes.worksheet.worksheet_id)}`, {
          replace: replaceOnNav,
        })
      } catch (err) {
        toast.error(err)
      } finally {
        setIntakeBusy(false)
      }
    },
    [models, navigate, openModelRunner],
  )

  // 从「问数据」经 /decisions/new?turn=... 进入：用户已明确点击「带入本轮数据去决策推演」，
  // 一步直达路径 A 假设推演工作表（后端自动把查数问句转化为行动目标，不再回弹提示卡）
  useEffect(() => {
    const isNewEntry = location.pathname === '/decisions/new'
    const turnId = searchParams.get('turn') || searchParams.get('turnId')
    const q = searchParams.get('q') || searchParams.get('trigger') || ''
    if (!autoIntakeRanRef.current && (isNewEntry || turnId)) {
      autoIntakeRanRef.current = true
      if (q) setProblemInput(q)
      if (turnId) {
        void openWorksheetNow(q, turnId, isNewEntry)
      } else {
        void runIntakeAndRoute(q, null, isNewEntry)
      }
    }
  }, [location.pathname, openWorksheetNow, runIntakeAndRoute, searchParams])

  const handleRunGovernedEval = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!selectedModel) return
    const facts: Record<string, unknown> = {}
    for (const f of selectedModel.facts ?? []) {
      const raw = (factInputs[f.key] ?? '').trim()
      if (!raw) continue
      if (f.value_type === 'string') {
        facts[f.key] = raw
      } else {
        const num = Number(raw)
        if (!Number.isNaN(num)) facts[f.key] = num
      }
    }
    const policy: Record<string, number> = {}
    for (const p of selectedModel.policy_defs ?? []) {
      const raw = (policyInputs[p.key] ?? '').trim()
      if (!raw) continue
      const num = Number(raw)
      if (!Number.isNaN(num)) policy[p.key] = num
    }
    const payload: Record<string, unknown> = {
      method_id: selectedModel.model_id,
      decision_domain: selectedModel.decision_domain,
      autonomy_level: autonomy,
      trigger_event: triggerText.trim() || selectedModel.title,
      facts,
      policy,
    }
    await submitEvaluation(payload)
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
          {/* 1. 统一入口输入栏 */}
          <section className="rounded-lg border bg-panel p-4 space-y-3" data-decision-intake-card="">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-sm font-semibold text-fg">
                <Compass size={15} className="text-[var(--accent)]" aria-hidden />
                <span>描述你想解决的经营问题或待权衡方案</span>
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
                disabled={intakeBusy}
                data-intake-input=""
              />
              <button
                type="submit"
                className="btn btn-primary btn-sm shrink-0"
                disabled={intakeBusy}
                data-intake-submit=""
              >
                {intakeBusy ? <Spinner size={12} /> : <Sparkles size={13} aria-hidden />}
                {intakeBusy ? '正在分流分析…' : '开始分析'}
              </button>
            </form>

            {/* 从问数直达工作表时的即时进度条 */}
            {intakeBusy && activeTurnId && (
              <div
                className="flex items-center gap-2 rounded-md border bg-elev px-3 py-2 text-xs text-fg"
                data-turn-worksheet-loading=""
              >
                <Spinner size={13} />
                <span>正在提取本轮问数实测数据，并为您直接生成假设推演工作表…</span>
              </div>
            )}

            {/* 组合优化无已注册求解器：如实告知 + 降级入口 */}
            {intakeResult?.problem_shape === 'combinatorial' && intakeResult.solver_available === false && (
              <div
                className="space-y-2.5 rounded-md border p-3 text-xs"
                style={{
                  borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
                  background: 'var(--st-waiting-soft)',
                }}
                data-combinatorial-notice=""
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="space-y-1">
                    <div className="font-semibold text-fg">这类问题需要组合优化求解器，当前系统尚未注册</div>
                    <div className="leading-relaxed text-dim">{intakeResult.reason}</div>
                    <div className="text-2xs text-dim">
                      排产排序、排班、下料等问题的方案空间巨大，系统不会用模型手列 3 个方案冒充全局最优解。
                    </div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    aria-label="关闭提示"
                    onClick={() => setIntakeResult(null)}
                  >
                    <X size={12} />
                  </button>
                </div>
                <div className="flex flex-wrap items-center gap-2 pt-1 text-2xs">
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    disabled={intakeBusy}
                    onClick={() =>
                      void openWorksheetNow(
                        problemInput || intakeResult.refined_problem,
                        activeTurnId,
                        false,
                        true,
                      )
                    }
                    data-downgrade-combinatorial=""
                  >
                    降级为少量方案对比工作表 <ArrowRight size={11} aria-hidden />
                  </button>
                  {isBuilder ? (
                    <Link to="/decisions/models" className="btn btn-xs bg-panel">
                      前往模型库查看或补充求解器
                    </Link>
                  ) : (
                    <button
                      type="button"
                      className="btn btn-xs bg-panel"
                      onClick={() =>
                        toast.info('已记录求解器需求：请联系构建者在受管模型库中注册排产/排班求解器。')
                      }
                    >
                      通知构建者补充求解器
                    </button>
                  )}
                </div>
              </div>
            )}

            {/* L4 实时闭环控制拒答卡片 */}
            {intakeResult?.problem_shape === 'realtime_control' && (
              <div
                className="space-y-2.5 rounded-md border p-3 text-xs"
                style={{
                  borderColor: 'color-mix(in srgb, var(--st-failed) 45%, var(--border))',
                  background: 'var(--st-failed-soft)',
                }}
                data-realtime-control-notice=""
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="space-y-1">
                    <div className="font-semibold text-fg">属于 L4 实时闭环控制，超出本工作台决策范围</div>
                    <div className="leading-relaxed text-dim">{intakeResult.reason}</div>
                    <div className="text-2xs text-dim">
                      毫秒至分钟级的设备/工艺闭环调节应由现场 MES、APC 或 SCADA 控制系统承担。
                    </div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    aria-label="关闭提示"
                    onClick={() => setIntakeResult(null)}
                  >
                    <X size={12} />
                  </button>
                </div>
                <div className="flex flex-wrap items-center gap-2 pt-1 text-2xs">
                  <button
                    type="button"
                    className="text-dim underline underline-offset-2 hover:text-fg"
                    disabled={intakeBusy}
                    onClick={() => void openWorksheetNow(problemInput || intakeResult.refined_problem, activeTurnId)}
                    data-force-worksheet=""
                  >
                    如果是离线工艺方案评估，仍按方案对比建立工作表
                  </button>
                </div>
              </div>
            )}

            {/* 归因诊断分流卡片 */}
            {intakeResult?.problem_shape === 'diagnostic' && (
              <div
                className="space-y-2.5 rounded-md border p-3 text-xs"
                style={{
                  borderColor: 'color-mix(in srgb, var(--accent) 45%, var(--border))',
                  background: 'var(--st-running-soft)',
                }}
                data-diagnostic-notice=""
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="space-y-1">
                    <div className="font-semibold text-fg">这更像一次原因诊断问题，建议先做异动归因</div>
                    <div className="leading-relaxed text-dim">{intakeResult.reason}</div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    aria-label="关闭提示"
                    onClick={() => setIntakeResult(null)}
                  >
                    <X size={12} />
                  </button>
                </div>

                {intakeResult.rephrase_suggestions.length > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-2xs font-medium text-dim">若您已定位原因，可点击以下改进方案议题直接开始推演：</div>
                    <div className="flex flex-wrap gap-1.5">
                      {intakeResult.rephrase_suggestions.map((sug, idx) => (
                        <button
                          key={idx}
                          type="button"
                          className="btn btn-xs bg-panel text-left"
                          disabled={intakeBusy}
                          onClick={() => {
                            setProblemInput(sug)
                            void runIntakeAndRoute(sug, activeTurnId)
                          }}
                          data-rephrase-suggestion={idx}
                        >
                          {sug} <ArrowRight size={11} aria-hidden />
                        </button>
                      ))}
                    </div>
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-2 pt-1 text-2xs">
                  <Link
                    to={`/chat?q=${encodeURIComponent(problemInput || intakeResult.refined_problem)}`}
                    className="btn btn-xs btn-primary"
                    data-goto-diagnostic-chat=""
                  >
                    前往「问数据」做异动归因 <ArrowRight size={11} aria-hidden />
                  </Link>
                  <button
                    type="button"
                    className="text-dim underline underline-offset-2 hover:text-fg"
                    disabled={intakeBusy}
                    onClick={() => void openWorksheetNow(problemInput || intakeResult.refined_problem, activeTurnId)}
                    data-force-worksheet=""
                  >
                    仍按方案对比建立工作表
                  </button>
                </div>
              </div>
            )}

            {/* 纯查数/汇总类非决策提示卡（平和说明 + 可点击改写建议，不死拦） */}
            {intakeResult?.intent === 'not_decision' &&
              intakeResult.problem_shape !== 'diagnostic' &&
              intakeResult.problem_shape !== 'realtime_control' && (
              <div
                className="space-y-2.5 rounded-md border p-3 text-xs"
                style={{
                  borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
                  background: 'var(--st-waiting-soft)',
                }}
                data-not-decision-notice=""
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="space-y-1">
                    <div className="font-semibold text-fg">这更像一次信息查询或汇总需求</div>
                    <div className="leading-relaxed text-dim">{intakeResult.reason}</div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    aria-label="关闭提示"
                    onClick={() => setIntakeResult(null)}
                  >
                    <X size={12} />
                  </button>
                </div>

                {intakeResult.rephrase_suggestions.length > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-2xs font-medium text-dim">点击任一行动议题直接开始分析：</div>
                    <div className="flex flex-wrap gap-1.5">
                      {intakeResult.rephrase_suggestions.map((sug, idx) => (
                        <button
                          key={idx}
                          type="button"
                          className="btn btn-xs bg-panel text-left"
                          disabled={intakeBusy}
                          onClick={() => {
                            setProblemInput(sug)
                            void runIntakeAndRoute(sug, activeTurnId)
                          }}
                          data-rephrase-suggestion={idx}
                        >
                          {sug} <ArrowRight size={11} aria-hidden />
                        </button>
                      ))}
                    </div>
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-2 pt-1 text-2xs">
                  <Link to="/chat" className="font-medium text-[var(--accent)] hover:underline">
                    前往「问数据」查数或做汇总 →
                  </Link>
                  <span className="text-faint">·</span>
                  <button
                    type="button"
                    className="text-dim underline underline-offset-2 hover:text-fg"
                    disabled={intakeBusy}
                    onClick={() => void openWorksheetNow(problemInput || intakeResult.refined_problem, activeTurnId)}
                    data-force-worksheet=""
                  >
                    仍要以此议题建立假设推演工作表
                  </button>
                </div>
              </div>
            )}

            {/* 后台受管评估进度条 */}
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
            <section
              className="rounded-lg border border-[var(--accent)]/40 bg-panel p-4 space-y-3"
              data-governed-runner={selectedModel.model_id}
            >
              <div className="flex flex-wrap items-start justify-between gap-2 border-b pb-2.5">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-sm font-semibold text-fg">{selectedModel.title}</span>
                    <span className="mono chip">{selectedModel.model_id}@{selectedModel.version}</span>
                    <span className="chip">{selectedModel.industry}</span>
                    {selectedModel.simulation && selectedModel.simulation.distributions.length > 0 ? (
                      <span
                        className="rounded px-1.5 py-0.5 text-2xs font-medium"
                        style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
                      >
                        含 {selectedModel.simulation.trials.toLocaleString('zh-CN')} 次声明压测
                      </span>
                    ) : (
                      <span className="chip">纯确定性求解</span>
                    )}
                  </div>
                  {selectedModel.description && (
                    <p className="text-xs text-dim">{selectedModel.description}</p>
                  )}
                </div>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => {
                    setSelectedModelId(null)
                    if (searchParams.has('model')) {
                      const next = new URLSearchParams(searchParams)
                      next.delete('model')
                      setSearchParams(next, { replace: true })
                    }
                  }}
                >
                  <X size={12} aria-hidden /> 收起
                </button>
              </div>

              <form className="space-y-3" onSubmit={(e) => void handleRunGovernedEval(e)}>
                <div className="grid gap-3 sm:grid-cols-3">
                  <label className="space-y-1 text-xs sm:col-span-2">
                    <span className="font-medium text-dim">决策触发背景</span>
                    <input
                      type="text"
                      className="field w-full text-xs"
                      value={triggerText}
                      onChange={(e) => setTriggerText(e.target.value)}
                      data-runner-trigger=""
                    />
                  </label>
                  <label className="space-y-1 text-xs">
                    <span className="font-medium text-dim">自动化与审批级别</span>
                    <select
                      className="field w-full text-xs"
                      value={autonomy}
                      onChange={(e) => setAutonomy(e.target.value as AutonomyLevel)}
                      data-runner-autonomy=""
                    >
                      {(['L1', 'L2', 'L3'] as AutonomyLevel[]).map((lv) => (
                        <option key={lv} value={lv}>
                          {lv} · {AUTONOMY_META[lv].label}
                        </option>
                      ))}
                    </select>
                  </label>
                </div>

                {(selectedModel.facts?.length ?? 0) > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-2xs font-medium text-dim">业务事实输入</div>
                    <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                      {selectedModel.facts.map((f) => (
                        <label key={f.key} className="space-y-1 rounded border bg-bg p-2 text-2xs">
                          <div className="flex items-center justify-between gap-1">
                            <span className="font-medium text-fg">
                              {f.label}
                              {f.required && <span className="ml-0.5 text-[var(--st-failed)]">*</span>}
                            </span>
                            {f.unit && <span className="text-faint">{f.unit}</span>}
                          </div>
                          <input
                            type={f.value_type === 'string' ? 'text' : 'number'}
                            step={f.step ?? 'any'}
                            className="field w-full py-1 text-xs"
                            value={factInputs[f.key] ?? ''}
                            onChange={(e) => setFactInputs((prev) => ({ ...prev, [f.key]: e.target.value }))}
                            placeholder={f.binding ? `自动取数：${f.binding}` : '请输入数值'}
                            data-runner-fact={f.key}
                          />
                          {f.binding ? (
                            <div className="mono truncate text-2xs text-[var(--st-done)]">已绑定 {f.binding}</div>
                          ) : f.hint ? (
                            <div className="truncate text-faint" title={f.hint}>{f.hint}</div>
                          ) : null}
                        </label>
                      ))}
                    </div>
                  </div>
                )}

                {(selectedModel.policy_defs?.length ?? 0) > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-2xs font-medium text-dim">红线与护栏阈值</div>
                    <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                      {selectedModel.policy_defs.map((p) => (
                        <label key={p.key} className="space-y-1 rounded border bg-bg p-2 text-2xs">
                          <div className="flex items-center justify-between gap-1">
                            <span className="font-medium text-fg">{p.label}</span>
                            {p.unit && <span className="text-faint">{p.unit}</span>}
                          </div>
                          <input
                            type="number"
                            step={p.step ?? 'any'}
                            className="field w-full py-1 text-xs"
                            value={policyInputs[p.key] ?? ''}
                            onChange={(e) => setPolicyInputs((prev) => ({ ...prev, [p.key]: e.target.value }))}
                          />
                        </label>
                      ))}
                    </div>
                  </div>
                )}

                <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                  <span className="text-2xs text-faint">
                    审批角色：{selectedModel.approver_role} · 审批统一在「应用 → 待办收件箱」签批
                  </span>
                  <button
                    type="submit"
                    className="btn btn-primary btn-sm"
                    disabled={evalRunning}
                    data-runner-submit=""
                  >
                    {evalRunning ? <Spinner size={12} /> : <Play size={12} aria-hidden />}
                    {evalRunning ? '后台评估中…' : '运行受管评估'}
                  </button>
                </div>
              </form>
            </section>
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
                  body="在上方输入开放式经营目标（如「如何提升客流量」），即可立刻生成假设推演工作表。"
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
                            <span>{ws.parameters?.length ?? 0} 个参数</span>
                            <span>·</span>
                            <span>{ws.options?.length ?? 0} 个方案</span>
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
                <div className="mt-2 flex flex-wrap gap-4 text-2xs text-dim">
                  <span>活跃资源占坑：{expSummary.reservations} 条</span>
                  <span>已注册事件触发器：{expSummary.triggers} 条</span>
                </div>
              )}
            </section>
          )}
        </div>
      </div>
    </div>
  )
}
