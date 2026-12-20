/**
 * 模型库「运行表现与校准」标签页（供 ModelLibrary 复用）：
 * - 展示各模型样本数、改选率、各指标偏差中位数；
 * - 样本少于 5 条时如实提示「样本不足」不生成校准建议；
 * - 支持一键采纳校准建议生成新草稿版本（发布前须经黄金样例校验）及后台历史策略回放。
 */
import { useCallback, useEffect, useState } from 'react'
import { Activity, CheckCircle2, Play, Sparkles } from 'lucide-react'
import { api } from '../../api/client'
import type {
  CalibrationProposal,
  DecisionModel,
  ModelPerformanceReport,
  PolicyReplayReport,
} from '../../api/decisions'
import { followPlatformJob } from '../../api/jobs'
import { EmptyState, Spinner, toast } from '../../components/ui'
import { useBackgroundTasks } from '../../store/backgroundTasks'

export function ModelPerformanceTab({
  models,
  onDraftCreated,
}: {
  models: DecisionModel[]
  onDraftCreated: (draft: DecisionModel) => Promise<void>
}) {
  const [selectedId, setSelectedId] = useState<string>(models[0]?.model_id ?? '')
  const [perf, setPerf] = useState<ModelPerformanceReport | null>(null)
  const [loading, setLoading] = useState(false)
  const [acceptingId, setAcceptingId] = useState<string | null>(null)
  const [replaying, setReplaying] = useState(false)
  const [replayReport, setReplayReport] = useState<PolicyReplayReport | null>(null)
  const [replayPatchText, setReplayPatchText] = useState('{}')

  useEffect(() => {
    if (!selectedId && models.length > 0) {
      setSelectedId(models[0].model_id)
    }
  }, [models, selectedId])

  const loadPerf = useCallback(async (mid: string) => {
    if (!mid) return
    setLoading(true)
    setReplayReport(null)
    try {
      const res = await api.decisions.getModelPerformance(mid)
      setPerf(res)
    } catch (err) {
      toast.error(err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (selectedId) void loadPerf(selectedId)
  }, [loadPerf, selectedId])

  const handleAccept = async (proposal: CalibrationProposal) => {
    if (!selectedId) return
    setAcceptingId(proposal.proposal_id)
    try {
      const res = await api.decisions.acceptCalibration(selectedId, {
        proposal_id: proposal.proposal_id,
        note: proposal.title,
      })
      toast.ok(res.summary || `已生成校准草稿 v${res.model.version}`)
      await onDraftCreated(res.model)
    } catch (err) {
      toast.error(err)
    } finally {
      setAcceptingId(null)
    }
  }

  const handleReplay = async () => {
    if (!selectedId) return
    let patch: Record<string, unknown> = {}
    try {
      patch = JSON.parse(replayPatchText || '{}') as Record<string, unknown>
    } catch {
      toast.info('候选策略参数 JSON 语法无效，请检查后重试')
      return
    }
    setReplaying(true)
    try {
      const job = await api.decisions.replayModelBackground(selectedId, {
        policy_overrides: patch,
        limit: 100,
      })
      useBackgroundTasks.getState().upsertPlatformJob(job)
      const { result } = await followPlatformJob<PolicyReplayReport>(job, {
        onUpdate: (j) => useBackgroundTasks.getState().upsertPlatformJob(j),
      })
      setReplayReport(result)
      toast.ok(`历史策略回放已完成（共评估 ${result.cases_evaluated} 条）`)
    } catch (err) {
      toast.error(err)
    } finally {
      setReplaying(false)
    }
  }

  if (models.length === 0) {
    return <EmptyState icon={<Activity size={24} />} title="暂无受管决策模型" />
  }

  return (
    <div className="space-y-4" data-model-performance-tab="">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-panel p-3">
        <label className="flex items-center gap-2 text-xs">
          <span className="font-medium text-dim">选择受管模型</span>
          <select
            className="field text-xs"
            value={selectedId}
            onChange={(e) => setSelectedId(e.target.value)}
            data-perf-model-select=""
          >
            {models.map((m) => (
              <option key={m.model_id} value={m.model_id}>
                {m.title}（{m.model_id}@{m.version}）
              </option>
            ))}
          </select>
        </label>
        {perf && (
          <span className="text-2xs text-dim" data-perf-status-msg="">
            {perf.status_message}
          </span>
        )}
      </div>

      {loading ? (
        <div className="flex items-center gap-2 py-6 text-xs text-faint">
          <Spinner size={13} /> 正在统计模型运行表现与偏差…
        </div>
      ) : perf ? (
        <>
          <div className="grid gap-3 sm:grid-cols-4">
            <div className="rounded-lg border bg-panel p-3">
              <div className="text-2xs text-faint">累计评估 / 已执行</div>
              <div className="tnum mt-1 text-lg font-semibold text-fg">
                {perf.total_decisions} / {perf.total_executed}
              </div>
            </div>
            <div className="rounded-lg border bg-panel p-3">
              <div className="text-2xs text-faint">人工改选率</div>
              <div className="tnum mt-1 text-lg font-semibold text-fg">
                {(perf.override_rate * 100).toFixed(1)}%
              </div>
              <div className="text-2xs text-dim">改选 {perf.total_overridden} 次</div>
            </div>
            <div className="rounded-lg border bg-panel p-3">
              <div className="text-2xs text-faint">已回填结果样本</div>
              <div className="tnum mt-1 text-lg font-semibold text-fg">
                {perf.outcome_count} / {perf.min_outcome_samples}
              </div>
              <div className="text-2xs text-dim">{perf.sufficient_samples ? '满足校准门槛' : '样本不足'}</div>
            </div>
            <div className="rounded-lg border bg-panel p-3">
              <div className="text-2xs text-faint">显著偏差记录</div>
              <div className="tnum mt-1 text-lg font-semibold text-fg">{perf.total_drifted}</div>
            </div>
          </div>

          {Object.keys(perf.median_drift_by_metric).length > 0 && (
            <section className="rounded-lg border bg-panel p-3.5 space-y-2">
              <h3 className="text-xs font-semibold text-fg">各指标事后相对偏差中位数</h3>
              <div className="grid gap-2 sm:grid-cols-3 text-2xs">
                {Object.entries(perf.median_drift_by_metric).map(([mk, st]) => (
                  <div key={mk} className="rounded border bg-bg p-2.5">
                    <div className="mono font-semibold text-fg">{mk}</div>
                    <div className="tnum mt-1 text-dim">
                      中位偏差：{(st.median_relative_drift * 100).toFixed(1)}%（均值 {(st.mean_relative_drift * 100).toFixed(1)}%，{st.count} 笔）
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}

          <section className="rounded-lg border bg-panel p-3.5 space-y-2.5" data-calibration-proposals="">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
              <Sparkles size={13} className="text-[var(--accent)]" aria-hidden />
              <span>闭环校准建议</span>
            </div>
            {!perf.sufficient_samples ? (
              <div className="rounded-md border border-dashed bg-bg p-3 text-2xs text-dim" data-insufficient-samples="">
                样本不足：当前已回填结果的记录为 {perf.outcome_count} 条，达到 {perf.min_outcome_samples} 条后系统才会基于偏差与改选模式生成校准建议。
              </div>
            ) : perf.proposals.length === 0 ? (
              <div className="flex items-center gap-1.5 rounded-md border bg-bg p-3 text-2xs text-dim">
                <CheckCircle2 size={13} className="text-[var(--st-done)]" aria-hidden />
                <span>当前模型预测偏差与改选率处于合理区间，暂无待校准项。</span>
              </div>
            ) : (
              <div className="space-y-2">
                {perf.proposals.map((p) => (
                  <div key={p.proposal_id} className="flex flex-wrap items-start justify-between gap-2 rounded-md border bg-bg p-3 text-2xs">
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-fg">{p.title}</span>
                        <span className="chip">{p.evidence_count} 条证据</span>
                      </div>
                      <p className="text-dim">{p.summary}</p>
                    </div>
                    <button
                      type="button"
                      className="btn btn-xs btn-primary shrink-0"
                      disabled={acceptingId === p.proposal_id}
                      onClick={() => void handleAccept(p)}
                      data-accept-proposal={p.proposal_id}
                    >
                      {acceptingId === p.proposal_id ? <Spinner size={11} /> : null} 采纳生成草稿
                    </button>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="rounded-lg border bg-panel p-3.5 space-y-2.5" data-policy-replay-section="">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-xs font-semibold text-fg">历史策略回放验真</h3>
                <p className="text-2xs text-faint">输入候选策略覆盖参数（JSON），在历史封存快照上重放并对比推荐变化率</p>
              </div>
              <button
                type="button"
                className="btn btn-xs btn-primary"
                disabled={replaying}
                onClick={() => void handleReplay()}
                data-run-policy-replay=""
              >
                {replaying ? <Spinner size={11} /> : <Play size={11} aria-hidden />}
                {replaying ? '后台回放中…' : '运行历史回放'}
              </button>
            </div>
            <textarea
              rows={2}
              className="field mono w-full text-2xs"
              value={replayPatchText}
              onChange={(e) => setReplayPatchText(e.target.value)}
              placeholder='例如：{"min_margin": 0.18}'
            />
            {replayReport && (
              <div className="rounded border bg-bg p-2.5 text-2xs space-y-1" data-replay-result="">
                <div className="font-medium text-fg">
                  共回放 {replayReport.cases_evaluated} 条历史决策，推荐发生变化 {replayReport.cases_changed} 条（变化率{' '}
                  {(replayReport.flip_rate * 100).toFixed(1)}%），新拦截历史亏损案例 {replayReport.newly_blocked_loss_cases} 条
                </div>
              </div>
            )}
          </section>
        </>
      ) : null}
    </div>
  )
}
