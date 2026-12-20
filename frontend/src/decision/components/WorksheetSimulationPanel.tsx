/**
 * 路径 A：工作表不确定性概率模拟面板（复用平台后台作业 `decision_worksheet_simulate`）。
 *
 * - 支持为每个「假设」参数设置分布（默认三角分布，可改正态/均匀），「实测」参数默认不扰动但可手动开启；
 * - 后台运行最高支持 200,000 次蒙特卡洛抽样，切页或刷新不中断并自动续接；
 * - 如实展示局限声明：参数之间按相互独立处理，分布来自假设区间而非实测分布。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Activity, ChevronDown, ChevronRight, Info, Play, Square } from 'lucide-react'
import { api } from '../../api/client'
import type {
  RankingMode,
  UiMetricSpec,
  Worksheet,
  WorksheetSimulationResult,
} from '../../api/decisions'
import { followPlatformJob, type PlatformJob } from '../../api/jobs'
import { Spinner, toast } from '../../components/ui'
import { useAttachPlatformJob } from '../../lib/useAttachPlatformJob'
import { useBackgroundTasks } from '../../store/backgroundTasks'
import { formatDecisionMetric } from './format'

type DistKind = 'triangular' | 'normal' | 'uniform'

interface LocalDistConfig {
  enabled: boolean
  kind: DistKind
}

const TRIAL_PRESETS = [
  { value: 10_000, label: '10,000 次（默认）' },
  { value: 50_000, label: '50,000 次' },
  { value: 200_000, label: '200,000 次（高精度）' },
]

const DIST_SOURCE_META: Record<string, { label: string; color: string; bg: string }> = {
  history: { label: '历史统计', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  forecast: { label: '区间预测', color: 'var(--accent)', bg: 'var(--st-running-soft)' },
  user_defined: { label: '人工设定', color: 'var(--text-dim)', bg: 'var(--bg-elev)' },
  ai_assumption: { label: 'AI 假设', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
}

export function WorksheetSimulationPanel({
  worksheet,
  values,
  rankingMode,
  objWeights,
  objDirections,
  outcomeSpec,
}: {
  worksheet: Worksheet
  values: Record<string, number>
  rankingMode: RankingMode
  objWeights: Record<string, number>
  objDirections: Record<string, 'maximize' | 'minimize'>
  outcomeSpec: UiMetricSpec | null
}) {
  const [trials, setTrials] = useState<number>(10_000)
  const [seed, setSeed] = useState<number>(42)
  const [distOpen, setDistOpen] = useState(false)
  const [distConfig, setDistConfig] = useState<Record<string, LocalDistConfig>>({})
  const [result, setResult] = useState<WorksheetSimulationResult | null>(null)
  const [activeJob, setActiveJob] = useState<PlatformJob | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    const init: Record<string, LocalDistConfig> = {}
    for (const p of worksheet.parameters) {
      const defaultEnabled =
        p.provenance === 'assumption' || p.distribution_source === 'history' || p.distribution_source === 'forecast'
      const savedKind = String(
        (p.distribution as { kind?: string } | null)?.kind ||
          (p.distribution_source === 'history' || p.distribution_source === 'forecast' ? 'normal' : 'triangular'),
      )
      init[p.key] = {
        enabled: defaultEnabled,
        kind: savedKind === 'normal' || savedKind === 'uniform' ? savedKind : 'triangular',
      }
    }
    setDistConfig(init)
    setResult(null)
  }, [worksheet.worksheet_id, worksheet.parameters])

  useEffect(() => () => abortRef.current?.abort(), [])

  useAttachPlatformJob<WorksheetSimulationResult>({
    enabled: Boolean(worksheet.worksheet_id),
    kind: 'decision_worksheet_simulate',
    onAttach: (job) => {
      if ((job.meta as { worksheet_id?: string } | undefined)?.worksheet_id === worksheet.worksheet_id) {
        setActiveJob(job)
      }
    },
    onUpdate: (job) => {
      if ((job.meta as { worksheet_id?: string } | undefined)?.worksheet_id === worksheet.worksheet_id) {
        setActiveJob(job)
      }
    },
    onSucceeded: (simRes, job) => {
      if ((job.meta as { worksheet_id?: string } | undefined)?.worksheet_id === worksheet.worksheet_id) {
        setActiveJob(null)
        if (simRes) setResult(simRes)
      }
    },
    onError: (err) => {
      setActiveJob(null)
      toast.error(err)
    },
  })

  const enabledCount = useMemo(
    () => worksheet.parameters.filter((p) => distConfig[p.key]?.enabled ?? p.provenance === 'assumption').length,
    [distConfig, worksheet.parameters],
  )

  const running =
    submitting || Boolean(activeJob && (activeJob.status === 'queued' || activeJob.status === 'running'))

  const handleRunSimulation = useCallback(async () => {
    setSubmitting(true)
    const distributions: Record<string, Record<string, unknown>> = {}
    for (const p of worksheet.parameters) {
      const cfg = distConfig[p.key] ?? { enabled: p.provenance === 'assumption', kind: 'triangular' as DistKind }
      distributions[p.key] = {
        enabled: cfg.enabled,
        kind: cfg.kind,
        low: p.range[0],
        high: p.range[1],
        mode: values[p.key] ?? p.value,
      }
    }
    try {
      const job = await api.decisions.simulateWorksheetBackground(worksheet.worksheet_id, {
        trials,
        seed,
        distributions,
        overrides: values,
        ranking_mode: rankingMode,
        objective_weights: objWeights,
        objective_directions: objDirections,
      })
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      useBackgroundTasks.getState().upsertPlatformJob(job)
      setActiveJob(job)
      setSubmitting(false)
      const { result: simRes } = await followPlatformJob<WorksheetSimulationResult>(job, {
        signal: controller.signal,
        onUpdate: (j) => {
          useBackgroundTasks.getState().upsertPlatformJob(j)
          setActiveJob(j)
        },
      })
      setActiveJob(null)
      setResult(simRes)
      toast.ok(`已完成 ${simRes.trials.toLocaleString('zh-CN')} 次不确定性模拟`)
    } catch (err) {
      setSubmitting(false)
      setActiveJob(null)
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        toast.error(err)
      }
    }
  }, [distConfig, objDirections, objWeights, rankingMode, seed, trials, values, worksheet.parameters, worksheet.worksheet_id])

  const handleCancel = useCallback(async () => {
    if (!activeJob) return
    try {
      const updated = await api.jobs.cancel(activeJob.job_id)
      useBackgroundTasks.getState().upsertPlatformJob(updated)
      setActiveJob(null)
    } catch {
      /* 忽略已结束任务取消竞态 */
    }
  }, [activeJob])

  return (
    <section className="rounded-lg border bg-panel p-4 space-y-3" data-worksheet-simulation="">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="space-y-0.5">
          <h2 className="flex items-center gap-1.5 text-xs font-semibold text-fg">
            <Activity size={14} className="text-[var(--accent)]" aria-hidden />
            不确定性模拟（蒙特卡洛概率评估）
          </h2>
          <p className="text-2xs text-faint">
            在假设区间内随机抽样并评估每个方案的胜出概率、硬约束违约概率与分位数区间（后台运行，切页不中断）
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <select
            className="field py-1 text-2xs"
            value={trials}
            onChange={(e) => setTrials(Number(e.target.value))}
            aria-label="模拟次数"
            data-sim-trials=""
          >
            {TRIAL_PRESETS.map((p) => (
              <option key={p.value} value={p.value}>
                {p.label}
              </option>
            ))}
          </select>
          <label className="inline-flex items-center gap-1 text-2xs text-dim">
            <span>种子</span>
            <input
              type="number"
              className="field tnum w-16 py-1 text-2xs"
              value={seed}
              onChange={(e) => setSeed(Number(e.target.value) || 42)}
              aria-label="随机种子"
              data-sim-seed=""
            />
          </label>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={running || enabledCount === 0}
            onClick={() => void handleRunSimulation()}
            data-sim-run=""
          >
            {running ? <Spinner size={11} /> : <Play size={11} aria-hidden />}
            {running ? '模拟运行中…' : '开始概率模拟'}
          </button>
        </div>
      </div>

      {/* 如实声明局限与分布来源 */}
      <div className="flex items-start gap-1.5 rounded-md border bg-bg px-2.5 py-2 text-2xs text-dim" data-sim-disclaimer="">
        <Info size={12} className="mt-0.5 shrink-0 text-faint" aria-hidden />
        <span>
          {result?.assumptions_note ||
            '参数之间按相互独立处理；历史与预测指标采用 P10–P90 分布，其余参数来自假设区间。固定同一种子可完全复现结果。'}
        </span>
      </div>

      {/* 可折叠参数分布配置 */}
      <div>
        <button
          type="button"
          className="inline-flex items-center gap-1 text-2xs font-medium text-dim hover:text-fg"
          onClick={() => setDistOpen((v) => !v)}
          data-sim-dist-toggle=""
        >
          {distOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
          参数扰动分布配置（当前启用 {enabledCount} / {worksheet.parameters.length} 项）
        </button>
        {distOpen && (
          <div className="mt-2 grid gap-2 sm:grid-cols-2">
            {worksheet.parameters.map((p) => {
              const cfg = distConfig[p.key] ?? {
                enabled: p.provenance === 'assumption',
                kind: 'triangular' as DistKind,
              }
              return (
                <div key={p.key} className="flex items-center justify-between gap-2 rounded border bg-bg px-2.5 py-1.5 text-2xs">
                  <label className="flex min-w-0 items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={cfg.enabled}
                      onChange={(e) =>
                        setDistConfig((prev) => ({
                          ...prev,
                          [p.key]: { ...cfg, enabled: e.target.checked },
                        }))
                      }
                    />
                    <span className="truncate font-medium text-fg">{p.label}</span>
                    {(() => {
                      const ds = DIST_SOURCE_META[p.distribution_source ?? 'ai_assumption'] ?? DIST_SOURCE_META.ai_assumption
                      return (
                        <span
                          className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium"
                          style={{ color: ds.color, background: ds.bg }}
                          title={p.distribution_note || ds.label}
                          data-dist-source={p.distribution_source ?? 'ai_assumption'}
                        >
                          {p.distribution_note ? p.distribution_note.slice(0, 12) : ds.label}
                        </span>
                      )
                    })()}
                  </label>
                  <select
                    className="field py-0.5 text-2xs"
                    disabled={!cfg.enabled}
                    value={cfg.kind}
                    onChange={(e) =>
                      setDistConfig((prev) => ({
                        ...prev,
                        [p.key]: { ...cfg, kind: e.target.value as DistKind },
                      }))
                    }
                    aria-label={`${p.label} 分布类型`}
                  >
                    <option value="triangular">三角分布</option>
                    <option value="normal">正态分布</option>
                    <option value="uniform">均匀分布</option>
                  </select>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {/* 后台进度条 */}
      {running && activeJob && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-3 py-2 text-2xs" data-sim-progress="">
          <div className="flex items-center gap-2 text-fg">
            <Spinner size={12} />
            <span>{activeJob.phase || '正在后台执行蒙特卡洛模拟…'}</span>
            <span className="tnum text-faint">{activeJob.progress_pct}%</span>
          </div>
          <button type="button" className="btn btn-xs btn-ghost" onClick={() => void handleCancel()}>
            <Square size={10} aria-hidden /> 取消
          </button>
        </div>
      )}

      {/* 模拟结果表格 */}
      {result && (
        <div className="space-y-2" data-sim-result="">
          <div className="flex flex-wrap items-center justify-between gap-2 text-2xs text-dim">
            <span>
              已完成 <strong className="tnum text-fg">{result.trials.toLocaleString('zh-CN')}</strong> 次模拟（种子{' '}
              <span className="mono">{result.seed}</span>，扰动 {result.perturbed_parameters.length} 项参数
              {(result.ai_assumption_param_count ?? 0) > 0
                ? `，其中有 ${result.ai_assumption_param_count} 个关键参数仍是 AI 假设`
                : ''}
              ）
            </span>
            <span className="tnum text-faint">耗时 {result.elapsed_ms} ms</span>
          </div>
          <div className="overflow-x-auto rounded border bg-bg text-2xs">
            <table className="w-full text-left">
              <thead className="border-b bg-elev text-dim">
                <tr>
                  <th className="px-2.5 py-1.5">方案</th>
                  <th className="px-2.5 py-1.5 text-right">最优概率</th>
                  <th className="px-2.5 py-1.5 text-right">违约概率</th>
                  <th className="px-2.5 py-1.5 text-right">{result.outcome_label} P10</th>
                  <th className="px-2.5 py-1.5 text-right">{result.outcome_label} P50</th>
                  <th className="px-2.5 py-1.5 text-right">{result.outcome_label} P90</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {worksheet.options.map((opt) => {
                  const winP = result.win_probability_by_option[opt.option_id] ?? 0
                  const breachP = result.breach_probability_by_option[opt.option_id] ?? 0
                  const pct = result.percentiles_by_option[opt.option_id]
                  const fmt = outcomeSpec?.format
                  const unit = outcomeSpec?.unit || result.outcome_unit
                  return (
                    <tr key={opt.option_id} data-sim-option-row={opt.option_id}>
                      <td className="px-2.5 py-1.5 font-medium text-fg">
                        <span className="mono">{opt.option_id}</span>
                        <span className="ml-1.5 text-faint">{opt.summary.slice(0, 22)}</span>
                      </td>
                      <td className="tnum px-2.5 py-1.5 text-right font-semibold text-fg">
                        {(winP * 100).toFixed(1)}%
                      </td>
                      <td
                        className="tnum px-2.5 py-1.5 text-right"
                        style={{ color: breachP > 0.05 ? 'var(--st-failed)' : 'var(--text-dim)' }}
                      >
                        {(breachP * 100).toFixed(1)}%
                      </td>
                      <td className="tnum px-2.5 py-1.5 text-right text-dim">
                        {formatDecisionMetric(pct?.p10, fmt, unit, result.outcome_key)}
                      </td>
                      <td className="tnum px-2.5 py-1.5 text-right font-medium text-fg">
                        {formatDecisionMetric(pct?.p50, fmt, unit, result.outcome_key)}
                      </td>
                      <td className="tnum px-2.5 py-1.5 text-right text-dim">
                        {formatDecisionMetric(pct?.p90, fmt, unit, result.outcome_key)}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  )
}
