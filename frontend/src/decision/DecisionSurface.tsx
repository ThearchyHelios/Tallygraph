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
import { AlertTriangle, BookmarkPlus, CheckCircle2, Download, ExternalLink, Eye, FileSearch, Link2, MessageSquare, ShieldAlert, SlidersHorizontal, UserCheck, X } from 'lucide-react'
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
  formatMetricDelta,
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
  onSolidifyBlueprint?: () => void
  busySolidify?: boolean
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
  onSolidifyBlueprint,
  busySolidify = false,
  canAccessProof = true,
}: DecisionSurfaceProps) {
  const defaultSelected = useMemo(() => {
    if (output.recommended_option_id) return output.recommended_option_id
    return output.options.find((o) => o.feasible)?.option_id ?? null
  }, [output.recommended_option_id, output.options])

  const [selectedOptionId, setSelectedOptionId] = useState<string | null>(defaultSelected)
  const [downloadingProof, setDownloadingProof] = useState(false)
  const [explainOpen, setExplainOpen] = useState(false)
  const [explainLog, setExplainLog] = useState<Array<{ q: string; a: string }>>([])
  const explainLogRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    setSelectedOptionId(defaultSelected)
  }, [output.decision_id, defaultSelected])

  useEffect(() => {
    setExplainLog([])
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

  const exportExecutiveBrief = () => {
    const rec = output.options.find((o) => o.option_id === output.recommended_option_id)
    const sim = output.simulation_summary
    const esc = (s: unknown) =>
      String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
    const optRows = output.options
      .map((o) => {
        const cells = metrics
          .slice(0, 4)
          .map((m) => `<td>${esc(formatDecisionMetric(o.projected_metrics?.[m.key], m.format, m.unit))}</td>`)
          .join('')
        const tag = o.option_id === output.recommended_option_id ? '【推荐】' : o.is_baseline ? '【基线】' : o.feasible ? '可行' : '破红线'
        return `<tr><td><strong>${esc(o.option_id)}</strong> ${tag}</td><td>${esc(o.summary)}</td>${cells}<td>${esc((o.trade_offs || []).join('；') || (o.constraint_violations || []).join('；'))}</td></tr>`
      })
      .join('')
    const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>${esc(headline)} · 决策简报</title>
<style>body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;max-width:960px;margin:28px auto;padding:0 20px;color:#111827;line-height:1.6}
h1{font-size:20px;margin:0 0 8px}h2{font-size:15px;margin:20px 0 8px;border-bottom:1px solid #e5e7eb;padding-bottom:4px}
.meta{color:#4b5563;font-size:12px;margin-bottom:16px}.hero{background:#f3f4f6;border-left:4px solid #2563eb;padding:12px 16px;border-radius:6px}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}th,td{border:1px solid #e5e7eb;padding:8px;text-align:left}th{background:#f9fafb}
ul{margin:6px 0;padding-left:20px;font-size:13px}@media print{body{margin:0}}</style></head><body>
<h1>${esc(headline)}</h1>
<div class="meta">状态：${esc(statusMeta.label)} ｜ 审批角色：${esc(output.required_approver_role || '业务负责人')} ｜ 仿真规模：${esc((sim?.mc_trials || sim?.evaluations || 0).toLocaleString('zh-CN'))} 次 ｜ 编号：${esc(output.decision_id)}</div>
${rec ? `<div class="hero"><strong>建议采纳 ${esc(rec.option_id)}：</strong>${esc(rec.summary)}<div style="margin-top:6px;font-size:13px;color:#374151">核心权衡：${esc((rec.trade_offs || []).join('；') || '无额外显著副作用')}</div></div>` : ''}
<h2>一、候选方案对比</h2>
<table><thead><tr><th>方案</th><th>行动摘要</th>${metrics.slice(0, 4).map((m) => `<th>${esc(m.label)}</th>`).join('')}<th>利弊与风险</th></tr></thead><tbody>${optRows}</tbody></table>
<h2>二、关键前置假设与证据来源</h2>
<ul>${output.assumptions.slice(0, 6).map((a) => `<li>${esc(a.label || a.key)}：${esc(a.value)}${a.note ? `（${esc(a.note)}）` : ''}</li>`).join('')}</ul>
<ul>${output.evidence_refs.slice(0, 6).map((e) => `<li>${esc(e.claim)}（来源：${esc(e.source)}）</li>`).join('')}</ul>
<h2>三、跟进与回滚预案</h2><p style="font-size:13px">${esc(output.rollback_or_followup)}</p>
</body></html>`
    const blob = new Blob([html], { type: 'text/html;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `decision-brief-${output.decision_id}.html`
    a.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    toast.ok('已导出 1 页高管决策简报（可直接浏览器打印为 PDF 或转发审阅）')
  }

  const answerDecisionQuestion = (q: string) => {
    const clean = q.trim()
    if (!clean) return
    const rec = output.options.find((o) => o.option_id === output.recommended_option_id)
    const base = output.options.find((o) => o.is_baseline)
    const infeasible = output.options.filter((o) => !o.feasible)
    const margins = output.simulation_summary?.safety_margins ?? []
    const fixes = output.simulation_summary?.minimal_fixes ?? []
    const primaryMetric = metrics[0]
    const recTail = rec && primaryMetric ? output.simulation_summary?.tail_risk_by_option?.[rec.option_id]?.[primaryMetric.key] : undefined
    const recWin = rec ? output.simulation_summary?.win_probability_by_option?.[rec.option_id] : undefined

    let answer: string
    if (clean.includes('为什么不') || clean.includes('破线') || clean.includes('不可行')) {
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
    } else if (clean.includes('最坏') || clean.includes('风险') || clean.includes('波动') || clean.includes('边际')) {
      const parts: string[] = []
      if (typeof recWin === 'number') {
        parts.push(`推荐方案在十万级情景仿真中的胜出概率为 ${(recWin * 100).toFixed(1)}%`)
      }
      if (recTail && primaryMetric) {
        parts.push(
          `指标「${primaryMetric.label}」较差底线（95% 置信）为 ${formatDecisionMetric(recTail.var95, primaryMetric.format, primaryMetric.unit)}，极端最差 5% 均值为 ${formatDecisionMetric(recTail.cvar95, primaryMetric.format, primaryMetric.unit)}`,
        )
      }
      if (margins.length > 0) {
        parts.push(`临界安全边际：${margins.slice(0, 2).map((m) => m.summary || `${m.option_id} 的 ${m.label || m.variable}`).join('；')}`)
      }
      answer = parts.join('\n') || '当前未检出高风险敏感波动项，可结合上方分布图与假设试算条复核边界。'
    } else if (clean.includes('前置假设')) {
      answer = output.assumptions.length > 0
        ? output.assumptions.slice(0, 5).map((a) => `• ${a.label || a.key} = ${String(a.value)}${a.note ? `（${a.note}）` : ''}`).join('\n')
        : '本次评估未引入额外显式前置假设，全部按已查证事实计算。'
    } else if (clean.includes('基线') || clean.includes('维持现状') || clean.includes('收益')) {
      if (rec && base) {
        const diffs = metrics
          .slice(0, 3)
          .map((m) => {
            const rv = formatDecisionMetric(rec.projected_metrics?.[m.key], m.format, m.unit)
            const bv = formatDecisionMetric(base.projected_metrics?.[m.key], m.format, m.unit)
            return `${m.label}：推荐方案 ${rv}（维持现状 ${bv}）`
          })
          .join('；')
        answer = `推荐方案 ${rec.option_id} 对比基线 ${base.option_id}：${diffs}。权衡代价：${rec.trade_offs.join('；') || '无额外显著副作用'}。`
      } else {
        answer = `当前状态为「${statusMeta.label}」，推荐方案为 ${output.recommended_option_id || '无'}。`
      }
    } else {
      answer = rec
        ? `当前系统推荐 ${rec.option_id}（${rec.summary}），需「${output.required_approver_role || '业务负责人'}」确认。证据来源共 ${output.evidence_refs.length} 条。`
        : `当前决策状态为「${statusMeta.label}」：${output.refusal_reason || statusMeta.summary}`
    }
    setExplainLog((prev) => [...prev, { q: clean, a: answer }])
  }

  const groundingStatus = output.ui_schema?.grounding_status
  const trustBadge =
    groundingStatus === 'verified_data'
      ? { label: '已查证数据驱动', cls: 'border-[var(--st-done)]/40 bg-[var(--st-done-soft)] text-[var(--st-done)]' }
      : groundingStatus === 'mixed_assumptions'
        ? { label: '实测数据 + 参考假设', cls: 'border-[var(--st-waiting)]/40 bg-[var(--st-waiting-soft)] text-[var(--st-waiting)]' }
        : groundingStatus === 'hypothetical_only'
          ? { label: '纯参考假设推演（未绑外部库）', cls: 'border-[var(--err)]/40 bg-[var(--st-failed-soft)] text-[var(--st-failed)]' }
          : null
  const primaryMetricSpec = metrics[0]
  const recWinProb = recommendedOption ? output.simulation_summary?.win_probability_by_option?.[recommendedOption.option_id] : undefined
  const recTailRisk = recommendedOption && primaryMetricSpec
    ? output.simulation_summary?.tail_risk_by_option?.[recommendedOption.option_id]?.[primaryMetricSpec.key]
    : undefined
  const topMargins = output.simulation_summary?.safety_margins ?? []
  const isJobRunning = Boolean(activeJob && (activeJob.status === 'queued' || activeJob.status === 'running'))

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
              {output.governance_tier === 'sandbox' ? (
                <span
                  className="rounded border px-1.5 py-0.5 text-2xs font-medium"
                  style={{
                    color: 'var(--st-waiting)',
                    background: 'var(--st-waiting-soft)',
                    borderColor: 'color-mix(in srgb, var(--st-waiting) 40%, var(--border))',
                  }}
                  data-decision-governance-tier="sandbox"
                >
                  沙盘演练态（L1 仅参考）
                </span>
              ) : (
                <span
                  className="rounded border px-1.5 py-0.5 text-2xs font-medium"
                  style={{
                    color: 'var(--st-done)',
                    background: 'var(--st-done-soft)',
                    borderColor: 'color-mix(in srgb, var(--st-done) 35%, var(--border))',
                  }}
                  data-decision-governance-tier="governed"
                >
                  正式受管态
                </span>
              )}
              {method?.title && (
                <span className="rounded border bg-bg px-1.5 py-0.5 text-2xs text-dim">
                  {method.title}
                </span>
              )}
              {trustBadge && (
                <span className={`rounded border px-1.5 py-0.5 text-2xs font-medium ${trustBadge.cls}`} data-decision-trust-badge="">
                  {trustBadge.label}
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
            {onSolidifyBlueprint && output.status === 'RECOMMENDED' && mode !== 'audit' && (
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                disabled={busySolidify}
                onClick={onSolidifyBlueprint}
                title="将当前决策模型的公式、方案结构与红线固化为企业受管决策蓝图，便于团队复用"
                data-decision-solidify-blueprint=""
              >
                {busySolidify ? <Spinner size={11} /> : <BookmarkPlus size={11} aria-hidden />} 固化为企业蓝图
              </button>
            )}
            <button type="button" className="btn btn-xs btn-ghost" onClick={exportExecutiveBrief} title="导出 1 页中文高管决策简报（可打印为 PDF 或转发）" data-decision-export-brief="">
              <Download size={11} aria-hidden /> 导出简报
            </button>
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
              <span className="font-semibold text-fg">确定性结论快问（严格基于本次求解结果，绝不编造数字）</span>
              <div className="flex items-center gap-1.5">
                <Link to="/chat" className="text-[var(--accent)] hover:underline">
                  前往问数据继续深聊 →
                </Link>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setExplainOpen(false)} aria-label="收起解读助手">
                  <X size={11} aria-hidden />
                </button>
              </div>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {[
                '为什么不选不可行方案？',
                '推荐方案比维持现状有什么收益与代价？',
                '最坏 5% 风险与临界点是什么？',
                '本次推演有哪些前置假设？',
              ].map((q) => (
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
              <div ref={explainLogRef} className="max-h-44 space-y-1.5 overflow-y-auto rounded border bg-bg p-2">
                {explainLog.map((item, i) => (
                  <div key={i} className="space-y-0.5">
                    <div className="font-medium text-fg">问：{item.q}</div>
                    <div className="whitespace-pre-line leading-relaxed text-dim">{item.a}</div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* 七阶段生命周期进度条：仅在后台推演运行中或审计模式下展示，避免常态干扰高管阅读结论 */}
      {(isJobRunning || mode === 'audit') && (
        <DecisionStageStepper
          output={output}
          activeJob={activeJob}
          hasExecuted={executedFlag}
          hasOutcome={hasOutcome}
          onCancelJob={onCancelJob}
        />
      )}

      {/* 缺数 / 拒答与不可行方案最小修复建议 */}
      <ExceptionStateCard
        key={`exc-${output.decision_id}`}
        output={output}
        factSchema={method?.fact_schema}
        busy={busySimulate}
        onSupplyMissingFacts={mode === 'workbench' ? onSupplyMissingFacts : undefined}
        onApplyMinimalFix={mode === 'workbench' ? onApplyMinimalFix : undefined}
      />

      {/* 经济学理智与隐含影子价格审计横幅 */}
      {output.economic_audit && output.economic_audit.findings && output.economic_audit.findings.length > 0 && (
        <div
          role="alert"
          className="space-y-1.5 rounded-lg border p-3 text-2xs"
          style={{
            borderColor: output.economic_audit.passed
              ? 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))'
              : 'color-mix(in srgb, var(--st-failed) 45%, var(--border))',
            background: output.economic_audit.passed ? 'var(--st-waiting-soft)' : 'var(--st-failed-soft)',
          }}
          data-decision-economic-audit=""
        >
          <div
            className="flex items-center gap-1.5 font-semibold"
            style={{ color: output.economic_audit.passed ? 'var(--st-waiting)' : 'var(--st-failed)' }}
          >
            {output.economic_audit.passed ? (
              <AlertTriangle size={13} aria-hidden />
            ) : (
              <ShieldAlert size={13} aria-hidden />
            )}
            经济学理智与隐含单位成本审计
          </div>
          <div className="leading-relaxed text-fg">{output.economic_audit.summary}</div>
          <ul className="space-y-0.5 text-dim">
            {output.economic_audit.findings.map((f, i) => (
              <li key={i}>· {f.message}</li>
            ))}
          </ul>
        </div>
      )}

      {/* 编译期量纲一致性校验明细（如有冲突时透明呈现） */}
      {output.dimensional_checks && output.dimensional_checks.length > 0 && (
        <div
          className="space-y-1 rounded-lg border p-3 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--st-failed) 45%, var(--border))',
            background: 'var(--st-failed-soft)',
          }}
          data-decision-dimensional-checks=""
        >
          <div className="font-semibold text-[var(--st-failed)]">量纲类型校验未通过</div>
          <ul className="space-y-0.5 text-fg">
            {output.dimensional_checks.map((c, i) => (
              <li key={i}>
                · <span className="mono">{c.expr}</span>：{c.message}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* 30 秒高管结论摘要卡（推演与签批模式统一置顶展示推荐行动、对比基线增量、胜率与最坏 5% 底线） */}
      {mode !== 'audit' && recommendedOption && (
        <div className="space-y-2.5 rounded-lg border bg-elev p-3.5" data-decision-approval-summary="">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5 text-xs font-semibold text-fg">
              <CheckCircle2 size={14} className="text-[var(--st-done)]" aria-hidden />
              <span>系统建议采纳 {recommendedOption.option_id}</span>
              {typeof recWinProb === 'number' && (
                <span className="rounded bg-[var(--st-done-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-done)]">
                  仿真胜率 {(recWinProb * 100).toFixed(1)}%
                </span>
              )}
              {recTailRisk && primaryMetricSpec && (
                <span className="rounded bg-[var(--st-waiting-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-waiting)]">
                  最差 5% 均值：{formatDecisionMetric(recTailRisk.cvar95, primaryMetricSpec.format, primaryMetricSpec.unit)}
                </span>
              )}
            </div>
            <span className="text-2xs text-dim">审批角色：{output.required_approver_role || '业务负责人'}</span>
          </div>
          <div className="text-sm font-medium leading-relaxed text-fg">{recommendedOption.summary}</div>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            {metrics.slice(0, 4).map((m) => {
              const delta = recommendedOption.metric_deltas_vs_baseline?.[m.key]
              return (
                <div key={m.key} className="rounded border bg-panel px-2.5 py-2">
                  <div className="text-2xs text-faint">{m.label}</div>
                  <div className="tnum mt-0.5 text-sm font-semibold text-fg">
                    {formatDecisionMetric(recommendedOption.projected_metrics?.[m.key], m.format, m.unit)}
                  </div>
                  {!recommendedOption.is_baseline && delta != null && Math.abs(delta) > 1e-9 && (
                    <div className="tnum text-2xs text-dim">
                      较维持现状 {formatMetricDelta(delta, m.format, m.unit)}
                    </div>
                  )}
                </div>
              )
            })}
          </div>
          {topMargins.length > 0 && (
            <div className="rounded border bg-panel px-2.5 py-1.5 text-2xs text-dim">
              <strong className="text-fg">头号临界风险提示：</strong>
              {topMargins[0].summary || `${topMargins[0].option_id} 的 ${topMargins[0].label || topMargins[0].variable} 临界值 ${String(topMargins[0].breach_threshold ?? '—')}`}
            </div>
          )}
        </div>
      )}

      {/* 方案权衡对比矩阵（签批模式下亦完整保留利弊权衡与区间，杜绝盲签） */}
      <OptionComparisonMatrix
        output={output}
        baselineOutput={baselineOutput}
        selectedOptionId={selectedOptionId}
        onSelectOption={mode !== 'audit' ? setSelectedOptionId : undefined}
        selectable={mode !== 'audit' && output.status === 'RECOMMENDED'}
        compact={false}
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
