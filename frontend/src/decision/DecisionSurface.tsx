/**
 * 契约驱动的三模式企业决策视图（DecisionSurface）。
 *
 * 同一份 DecisionOutput 在不同业务角色下按三种视图模式自动适配密度与交互边界：
 * - workbench（业务计划员）：全量推演工作台，含七阶段进度、方案对比、行业敏感性插件、What-If 假设滑块与执行条；
 * - approval（审批负责人）：一屏签字决策视图，突出业务标题、推荐结论、核心指标对比、一键导出证明包与签批动作；
 * - audit（财务与审计）：只读全链路留痕视图，默认展开证据溯源链、六项发前自检与防篡改封存核验。
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { CheckCircle2, Download, ExternalLink, Eye, FileSearch, Link2, MessageSquare, SlidersHorizontal, UserCheck, X } from 'lucide-react'
import clsx from 'clsx'
import { api } from '../api/client'
import type {
  HarnessCounterfactualFix,
  HarnessDecisionExecutionResult,
  HarnessDecisionJob,
  HarnessDecisionMethod,
  HarnessDecisionOutput,
  OverrideReasonCode,
} from '../api/harness'
import { Spinner, toast } from '../components/ui'
import { formatDateTime } from '../lib/format'
import {
  AUTONOMY_META,
  AssumptionList,
  ConstraintBadges,
  DECISION_STATUS_META,
  DecisionEvidenceDrawer,
  DecisionStageStepper,
  DomainVisualSlot,
  ExceptionStateCard,
  GovernanceActionBar,
  OptionComparisonMatrix,
  WhatIfControls,
  formatDecisionMetric,
  resolveMetricSpecs,
} from './DecisionPrimitives'

export type DecisionSurfaceMode = 'workbench' | 'approval' | 'audit'
export type DecisionRoleProfile = 'planner' | 'sales_vp' | 'finance'

export const ROLE_PROFILE_META: Record<
  DecisionRoleProfile,
  { label: string; defaultMode: DecisionSurfaceMode; hint: string }
> = {
  planner: { label: '业务计划员', defaultMode: 'workbench', hint: '侧重多方案权衡、敏感性仿真与假设调参' },
  sales_vp: { label: '审批负责人', defaultMode: 'approval', hint: '侧重一屏看清推荐结论、硬约束红线与签字动作' },
  finance: { label: '财务与审计', defaultMode: 'audit', hint: '侧重数据口径溯源、发前六项自检与防篡改封存' },
}

export interface DecisionSurfaceProps {
  output: HarnessDecisionOutput
  baselineOutput?: HarnessDecisionOutput | null
  triggerTitle?: string
  method?: HarnessDecisionMethod | null
  activeJob?: HarnessDecisionJob | null
  hasExecuted?: boolean
  hasOutcome?: boolean
  mode: DecisionSurfaceMode
  onModeChange?: (mode: DecisionSurfaceMode) => void
  roleProfile?: DecisionRoleProfile
  onRoleProfileChange?: (role: DecisionRoleProfile) => void
  execResult?: HarnessDecisionExecutionResult | null
  busySimulate?: boolean
  busyExecute?: boolean
  onCancelJob?: () => void
  onSimulate?: (payload: {
    assumptions_override: Record<string, number>
    policy_overrides?: Record<string, number>
  }) => void
  onExecute?: (payload: {
    option_id: string
    approved: boolean
    environment: 'simulated' | 'test' | 'prod'
    shadow: boolean
    override_reason_code?: OverrideReasonCode
    override_note?: string
    acknowledge_stale_diff?: boolean
    acknowledge_contention?: boolean
  }) => void
  onSupplyMissingFacts?: (supplied: Record<string, unknown>) => void
  onApplyMinimalFix?: (fix: HarnessCounterfactualFix) => void
  onRollback?: (payload: { reason: string; environment: 'simulated' | 'test' | 'prod' }) => void
  canAccessProof?: boolean
}

export function DecisionSurface({
  output,
  baselineOutput = null,
  triggerTitle,
  method = null,
  activeJob = null,
  hasExecuted = false,
  hasOutcome = false,
  mode,
  onModeChange,
  roleProfile,
  onRoleProfileChange,
  execResult = null,
  busySimulate = false,
  busyExecute = false,
  onCancelJob,
  onSimulate,
  onExecute,
  onSupplyMissingFacts,
  onApplyMinimalFix,
  onRollback,
  canAccessProof = true,
}: DecisionSurfaceProps) {
  const defaultSelected = useMemo(() => {
    if (output.recommended_option_id) return output.recommended_option_id
    return output.options.find((o) => o.feasible)?.option_id ?? null
  }, [output.recommended_option_id, output.options])

  const [selectedOptionId, setSelectedOptionId] = useState<string | null>(defaultSelected)
  const [downloadingProof, setDownloadingProof] = useState(false)
  const [explainOpen, setExplainOpen] = useState(false)
  const [explainQuery, setExplainQuery] = useState('')
  const [explainLog, setExplainLog] = useState<Array<{ q: string; a: string }>>([])
  const explainLogRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    setSelectedOptionId(defaultSelected)
  }, [output.decision_id, defaultSelected])

  useEffect(() => {
    setExplainLog([])
    setExplainQuery('')
  }, [output.decision_id])

  useEffect(() => {
    if (explainLogRef.current) {
      explainLogRef.current.scrollTop = explainLogRef.current.scrollHeight
    }
  }, [explainLog.length])

  const statusMeta = DECISION_STATUS_META[output.status] ?? DECISION_STATUS_META.REFUSED
  const autoMeta = AUTONOMY_META[output.autonomy_level] ?? AUTONOMY_META.L2
  const metrics = useMemo(() => resolveMetricSpecs(output), [output])
  const recommendedOption = useMemo(
    () => output.options.find((o) => o.option_id === output.recommended_option_id) ?? null,
    [output.options, output.recommended_option_id],
  )

  const headline = triggerTitle?.trim() || method?.title || output.decision_domain || '企业决策评估报告'
  const executedFlag =
    hasExecuted
    || execResult?.state === 'approved_and_executed'
    || execResult?.state === 'auto_executed_l3'

  const copyDecisionLink = async () => {
    const url = `${window.location.origin}/decisions/${encodeURIComponent(output.decision_id)}`
    try {
      await navigator.clipboard.writeText(url)
      toast.ok('已复制该决策单直达链接')
    } catch {
      toast.info(url)
    }
  }

  const downloadProof = async () => {
    if (!output.run_id) return
    setDownloadingProof(true)
    try {
      const { blob, name } = await api.harness.downloadRunProof(output.run_id)
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = name || `decision-proof-${output.decision_id}.json`
      a.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      toast.ok('已下载防篡改证明包')
    } catch (e) {
      toast.error(e)
    } finally {
      setDownloadingProof(false)
    }
  }

  const answerDecisionQuestion = (q: string) => {
    const clean = q.trim()
    if (!clean) return
    const rec = output.options.find((o) => o.option_id === output.recommended_option_id)
    const base = output.options.find((o) => o.is_baseline)
    const infeasible = output.options.filter((o) => !o.feasible)
    const margins = output.simulation_summary?.safety_margins ?? []
    const fixes = output.simulation_summary?.minimal_fixes ?? []

    let answer: string
    if (clean.includes('为什么不') || clean.includes('破线') || clean.includes('不可行') || clean.includes('OPT-1')) {
      if (infeasible.length === 0) {
        answer = '本次评估的全部候选方案均满足硬约束红线，推荐方案是基于多目标权重综合排序得分最高的可行解。'
      } else {
        const lines = infeasible.map(
          (o) => `• ${o.option_id}（${o.summary}）违反硬约束：${o.constraint_violations.join('；') || '未通过硬约束校验'}`,
        )
        if (fixes.length > 0) {
          lines.push(`• 最小修复边界：${fixes[0].summary}`)
        }
        answer = lines.join('\n')
      }
    } else if (clean.includes('风险') || clean.includes('波动') || clean.includes('前提') || clean.includes('边际')) {
      const parts: string[] = []
      if (margins.length > 0) {
        parts.push(`临界安全边际：${margins.slice(0, 2).map((m) => m.summary || `${m.option_id} 的 ${m.label || m.variable}`).join('；')}`)
      }
      if (output.assumptions.length > 0) {
        parts.push(`核心前置假设：${output.assumptions.slice(0, 3).map((a) => `${a.label || a.key}=${String(a.value)}`).join('、')}`)
      }
      answer = parts.join('\n') || '当前未检出高风险敏感波动项，可结合上方敏感性矩阵复核边界。'
    } else if (clean.includes('基线') || clean.includes('维持现状') || clean.includes('多赚') || clean.includes('收益')) {
      if (rec && base) {
        const diffs = metrics
          .slice(0, 3)
          .map((m) => {
            const rv = formatDecisionMetric(rec.projected_metrics?.[m.key], m.format)
            const bv = formatDecisionMetric(base.projected_metrics?.[m.key], m.format)
            return `${m.label}：推荐方案 ${rv}（维持现状 ${bv}）`
          })
          .join('；')
        answer = `推荐方案 ${rec.option_id} 对比基线 ${base.option_id}：${diffs}。权衡代价：${rec.trade_offs.join('；') || '无额外显著副作用'}。`
      } else {
        answer = `当前状态为「${statusMeta.label}」，推荐方案为 ${output.recommended_option_id || '无'}。`
      }
    } else {
      answer = rec
        ? `当前系统推荐 ${rec.option_id}（${rec.summary}），自动化等级 ${output.autonomy_level}，需「${output.required_approver_role || '业务负责人'}」确认。证据来源共 ${output.evidence_refs.length} 条，数据截止 ${formatDateTime(output.as_of_timestamp) || output.as_of_timestamp}。`
        : `当前决策状态为「${statusMeta.label}」：${output.refusal_reason || statusMeta.summary}`
    }
    setExplainLog((prev) => [...prev, { q: clean, a: answer }])
    setExplainQuery('')
  }

  return (
    <div className="space-y-3" data-decision-surface={mode} data-decision-id={output.decision_id}>
      {/* 顶部高管结论头与快捷操作条 */}
      <div className="rounded-lg border bg-panel p-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-[240px] flex-1 space-y-1.5">
            <div className="flex flex-wrap items-center gap-1.5">
              <span
                className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-2xs font-semibold"
                style={{ color: statusMeta.color, background: statusMeta.bg }}
                data-decision-status={output.status}
              >
                {statusMeta.label}
              </span>
              <span className="mono rounded border bg-elev px-1.5 py-0.5 text-2xs text-dim">
                {autoMeta.badge} · {autoMeta.label}
              </span>
              {method?.title && (
                <span className="rounded border bg-bg px-1.5 py-0.5 text-2xs text-dim">
                  {method.title}
                </span>
              )}
            </div>
            <h2 className="text-sm font-semibold leading-snug text-fg">{headline}</h2>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-2xs text-faint">
              <span>{statusMeta.summary}</span>
              <span className="mono">编号：{output.decision_id}</span>
              {output.created_at && <span>评估时间：{formatDateTime(output.created_at) || output.created_at}</span>}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {mode !== 'audit' && (
              <button
                type="button"
                aria-expanded={explainOpen}
                className={clsx('btn btn-xs', explainOpen ? 'btn-primary' : 'btn-ghost')}
                onClick={() => setExplainOpen((v) => !v)}
                data-decision-explain-toggle=""
              >
                <MessageSquare size={11} aria-hidden /> 决策解读助手
              </button>
            )}
            <button type="button" className="btn btn-xs btn-ghost" onClick={() => void copyDecisionLink()} title="复制决策直达链接">
              <Link2 size={11} aria-hidden /> 复制链接
            </button>
            {output.run_id && canAccessProof && (
              <>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  disabled={downloadingProof}
                  onClick={() => void downloadProof()}
                  title="下载密码学 SHA-256 证明包"
                >
                  {downloadingProof ? <Spinner size={11} /> : <Download size={11} aria-hidden />} 证明包
                </button>
                <a
                  href={api.harness.runBundleUrl(output.run_id)}
                  target="_blank"
                  rel="noreferrer"
                  className="btn btn-xs btn-ghost"
                  title="新窗口打开离线自核验审计页"
                >
                  <ExternalLink size={11} aria-hidden /> 审计页
                </a>
              </>
            )}
            {onRoleProfileChange && (
              <select
                aria-label="切换业务角色视图"
                className="field w-auto shrink-0 py-1 text-2xs"
                value={roleProfile ?? 'planner'}
                onChange={(e) => {
                  const nextRole = e.target.value as DecisionRoleProfile
                  onRoleProfileChange(nextRole)
                  const mapped = output.ui_schema?.default_modes_by_role?.[nextRole] ?? ROLE_PROFILE_META[nextRole].defaultMode
                  if (onModeChange && mapped) onModeChange(mapped)
                }}
              >
                {(Object.keys(ROLE_PROFILE_META) as DecisionRoleProfile[]).map((rk) => (
                  <option key={rk} value={rk}>
                    角色：{ROLE_PROFILE_META[rk].label}
                  </option>
                ))}
              </select>
            )}
            {onModeChange && (
              <div className="inline-flex rounded-md border bg-bg p-0.5 text-2xs" role="group" aria-label="视图模式切换">
                {(
                  [
                    { key: 'workbench', label: '推演', Icon: SlidersHorizontal },
                    { key: 'approval', label: '签批', Icon: UserCheck },
                    { key: 'audit', label: '审计', Icon: FileSearch },
                  ] as const
                ).map(({ key, label, Icon }) => (
                  <button
                    key={key}
                    type="button"
                    aria-pressed={mode === key}
                    className={clsx(
                      'inline-flex items-center gap-1 rounded px-2 py-1 transition-colors',
                      mode === key ? 'bg-accent-soft font-medium text-[var(--accent)]' : 'text-dim hover:text-fg',
                    )}
                    onClick={() => onModeChange(key)}
                  >
                    <Icon size={11} aria-hidden /> {label}
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>

        <div className="mt-3">
          <ConstraintBadges output={output} />
        </div>

        {explainOpen && mode !== 'audit' && (
          <div className="mt-3 space-y-2 rounded-lg border bg-elev p-3 text-2xs" data-decision-explain-drawer="">
            <div className="flex items-center justify-between gap-2">
              <span className="font-semibold text-fg">决策解读助手（基于确定性求解结果作答，不编造数字）</span>
              <div className="flex items-center gap-1.5">
                <Link to="/chat" className="text-[var(--accent)] hover:underline">
                  前往问数据深聊 →
                </Link>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setExplainOpen(false)} aria-label="收起解读助手">
                  <X size={11} aria-hidden />
                </button>
              </div>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {['为什么不选不可行方案？', '推荐方案比维持现状有什么收益与代价？', '哪些前提波动最容易突破红线？'].map((q) => (
                <button
                  key={q}
                  type="button"
                  className="rounded border bg-panel px-2 py-1 text-dim hover:border-[var(--accent)] hover:text-fg"
                  onClick={() => answerDecisionQuestion(q)}
                >
                  {q}
                </button>
              ))}
            </div>
            {explainLog.length > 0 && (
              <div ref={explainLogRef} className="max-h-40 space-y-1.5 overflow-y-auto rounded border bg-bg p-2">
                {explainLog.map((item, i) => (
                  <div key={i} className="space-y-0.5">
                    <div className="font-medium text-fg">问：{item.q}</div>
                    <div className="whitespace-pre-line leading-relaxed text-dim">{item.a}</div>
                  </div>
                ))}
              </div>
            )}
            <form
              className="flex gap-1.5"
              onSubmit={(e) => {
                e.preventDefault()
                answerDecisionQuestion(explainQuery)
              }}
            >
              <input
                aria-label="输入决策解读问题"
                className="field flex-1 text-xs"
                placeholder="输入关于方案权衡、红线原因或风险前提的问题…"
                value={explainQuery}
                onChange={(e) => setExplainQuery(e.target.value)}
              />
              <button type="submit" className="btn btn-xs btn-primary">
                解读
              </button>
            </form>
          </div>
        )}
      </div>

      {/* 七阶段生命周期可视化步进条 */}
      <DecisionStageStepper
        output={output}
        activeJob={activeJob}
        hasExecuted={executedFlag}
        hasOutcome={hasOutcome}
        onCancelJob={onCancelJob}
      />

      {/* 缺数 / 拒答与不可行方案最小修复建议 */}
      <ExceptionStateCard
        key={`exc-${output.decision_id}`}
        output={output}
        factSchema={method?.fact_schema}
        busy={busySimulate}
        onSupplyMissingFacts={mode === 'workbench' ? onSupplyMissingFacts : undefined}
        onApplyMinimalFix={mode === 'workbench' ? onApplyMinimalFix : undefined}
      />

      {/* 审批签批模式专属：一屏结论摘要卡 */}
      {mode === 'approval' && recommendedOption && (
        <div className="space-y-2.5 rounded-lg border bg-elev p-3.5" data-decision-approval-summary="">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
              <CheckCircle2 size={14} className="text-[var(--st-done)]" aria-hidden />
              系统推荐方案：{recommendedOption.option_id}
            </div>
            <span className="text-2xs text-dim">审批角色：{output.required_approver_role || '业务负责人'}</span>
          </div>
          <div className="text-sm font-medium leading-relaxed text-fg">{recommendedOption.summary}</div>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            {metrics.slice(0, 4).map((m) => (
              <div key={m.key} className="rounded border bg-panel px-2.5 py-2">
                <div className="text-2xs text-faint">{m.label}</div>
                <div className="tnum mt-0.5 text-sm font-semibold text-fg">
                  {formatDecisionMetric(recommendedOption.projected_metrics?.[m.key], m.format)}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 方案权衡对比矩阵（支持 What-If 与基准差异对比） */}
      <OptionComparisonMatrix
        output={output}
        baselineOutput={baselineOutput}
        selectedOptionId={selectedOptionId}
        onSelectOption={mode !== 'audit' ? setSelectedOptionId : undefined}
        selectable={mode !== 'audit' && output.status === 'RECOMMENDED'}
        compact={mode === 'approval'}
      />

      {/* 推演模式：行业可视化插槽 + What-If 假设滑块 */}
      {mode === 'workbench' && (
        <>
          <DomainVisualSlot output={output} />
          {onSimulate && (
            <WhatIfControls output={output} method={method} busy={busySimulate} onSimulate={onSimulate} />
          )}
        </>
      )}

      {/* 审批模式：签批动作条置于证据抽屉之前，确保一屏即可完成决策 */}
      {mode === 'approval' && onExecute && output.status === 'RECOMMENDED' && (
        <GovernanceActionBar
          key={`gov-approval-${output.decision_id}`}
          output={output}
          defaultShadow={baselineOutput ? baselineOutput.shadow_mode : output.shadow_mode}
          selectedOptionId={selectedOptionId}
          execResult={execResult}
          busy={busyExecute}
          onExecute={onExecute}
          onRollback={onRollback}
        />
      )}

      {/* 假设清单 */}
      <AssumptionList output={output} />

      {/* 证据溯源链与七阶段门禁（审计模式默认展开） */}
      <DecisionEvidenceDrawer
        key={`ev-${output.decision_id}`}
        output={output}
        defaultOpen={mode === 'audit'}
        canAccessProof={canAccessProof}
      />

      {/* 推演模式：底部执行治理条 */}
      {mode === 'workbench' && onExecute && output.status === 'RECOMMENDED' && (
        <GovernanceActionBar
          key={`gov-wb-${output.decision_id}`}
          output={output}
          defaultShadow={baselineOutput ? baselineOutput.shadow_mode : output.shadow_mode}
          selectedOptionId={selectedOptionId}
          execResult={execResult}
          busy={busyExecute}
          onExecute={onExecute}
          onRollback={onRollback}
        />
      )}

      {/* 审计模式只读说明 */}
      {mode === 'audit' && (
        <div className="flex items-center gap-1.5 rounded-lg border bg-elev px-3 py-2 text-2xs text-dim">
          <Eye size={12} aria-hidden />
          当前处于只读审计视图，展示完整数据截点、六项发前自检、七阶段门禁与防篡改封存凭证。
        </div>
      )}
    </div>
  )
}
