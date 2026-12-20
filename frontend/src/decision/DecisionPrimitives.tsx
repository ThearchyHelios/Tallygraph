/**
 * 契约驱动的企业决策智能 UI 通用原语与行业可视化插槽。
 *
 * 严格按三层架构实现（docs/zh-CN/decision-intelligence.md）：
 * - 第一层：7 个跨行业复用原语（方案权衡矩阵、约束与占坑徽章、可追溯证据抽屉、假设清单、What-If 推演滑块、
 *   分级治理签批条、缺数/拒答与最小修复卡片），仅依赖 DecisionOutput 契约与 ui_schema 元数据；
 * - 第三层：<DomainVisualSlot> 按 ui_schema.visual_plugin 挂载行业专属图表（内置制造业敏感性龙卷风图插件），
 *   未注册时自动降级为通用指标与安全边际摘要卡。
 */
import { useEffect, useMemo, useState } from 'react'
import type { ComponentType } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertCircle,
  AlertTriangle,
  Ban,
  Check,
  CheckCircle2,
  Clock,
  Download,
  ExternalLink,
  FileCheck2,
  Info,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Square,
  Wrench,
} from 'lucide-react'
import clsx from 'clsx'
import { api } from '../api/client'
import type {
  AutonomyLevel,
  CausalGrade,
  DecisionExecutionState,
  DecisionStatus,
  HarnessCounterfactualFix,
  HarnessDecisionExecutionResult,
  HarnessDecisionFactField,
  HarnessDecisionJob,
  HarnessDecisionMethod,
  HarnessDecisionOption,
  HarnessDecisionOutput,
  HarnessDecisionUiMetric,
  OverrideReasonCode,
} from '../api/harness'
import { Spinner, confirmDialog, toast } from '../components/ui'
import { formatDateTime } from '../lib/format'

export const DECISION_STATUS_META: Record<
  DecisionStatus,
  { label: string; color: string; bg: string; summary: string }
> = {
  RECOMMENDED: {
    label: '已生成推荐方案',
    color: 'var(--st-done)',
    bg: 'var(--st-done-soft)',
    summary: '关键事实齐全，至少存在一个满足全部硬约束的可行方案',
  },
  NEEDS_INPUT: {
    label: '待补齐关键数据',
    color: 'var(--st-waiting)',
    bg: 'var(--st-waiting-soft)',
    summary: '关键输入缺失或超期，系统拒绝编造默认值，请按缺口清单补齐后重算',
  },
  REFUSED: {
    label: '显式拒答',
    color: 'var(--st-failed)',
    bg: 'var(--st-failed-soft)',
    summary: '超出已验证方法边界、突破硬约束红线或未通过发前自检门禁',
  },
}

export const AUTONOMY_META: Record<AutonomyLevel, { badge: string; label: string; hint: string }> = {
  L1: { badge: 'L1', label: '决策支持', hint: '只读分析与仿真对比，需业务方自行拍板，禁止自动写回' },
  L2: { badge: 'L2', label: '决策增强', hint: '系统生成排序候选方案与利弊对比，需指定角色审批签字后方可执行' },
  L3: { badge: 'L3', label: '护栏内自动执行', hint: '落在安全护栏边界内可自动写回，超界立即升级为人工审批' },
  L4: { badge: 'L4', label: '自主闭环', hint: '高频实时控制回路，不走通用慢速审批链路' },
}

export const CAUSAL_GRADE_LABEL: Record<CausalGrade, { label: string; color: string }> = {
  deterministic_formula: { label: '确定性公式', color: 'var(--st-done)' },
  controlled_enrichment: { label: '受控规则校验', color: 'var(--accent)' },
  statistical_correlation: { label: '统计相关性', color: 'var(--st-waiting)' },
  explicit_assumption: { label: '显式前置假设', color: 'var(--text-dim)' },
}

export const OVERRIDE_REASONS: Array<{ code: OverrideReasonCode; label: string }> = [
  { code: 'strategic_customer', label: '战略大客户关系特批' },
  { code: 'unmodeled_constraint', label: '存在未建模的现场或业务约束' },
  { code: 'stale_fact', label: '评估依据事实已过时或有偏差' },
  { code: 'risk_preference', label: '管理层风险偏好或阶段目标调整' },
  { code: 'formula_bug', label: '求解口径或公式存在偏差' },
  { code: 'external_negotiation', label: '已与客户或上游合作方达成新商务条件' },
  { code: 'other', label: '其他原因（见备注）' },
]

export const EXECUTION_STATE_META: Record<
  DecisionExecutionState,
  { label: string; color: string; bg: string }
> = {
  read_only_l1: { label: '只读结论（L1）', color: 'var(--text-dim)', bg: 'var(--st-idle-soft)' },
  awaiting_approval: { label: '已生成审批待办', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
  approved_and_executed: { label: '已签批执行', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  auto_executed_l3: { label: 'L3 护栏内自动执行', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  escalated_to_l2: { label: '超护栏升级人工审批', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
  blocked_stale: { label: '数据过时或漂移已拦截', color: 'var(--st-failed)', bg: 'var(--st-failed-soft)' },
  blocked_contention: { label: '资源竞争冲突已拦截', color: 'var(--st-failed)', bg: 'var(--st-failed-soft)' },
  shadow_recorded: { label: '影子演练已留痕', color: 'var(--accent)', bg: 'var(--st-running-soft)' },
  refused_l4_hotpath: { label: 'L4 实时控制不支持人工慢通道', color: 'var(--st-failed)', bg: 'var(--st-failed-soft)' },
  rejected: { label: '已驳回', color: 'var(--st-cancelled)', bg: 'var(--st-cancelled-soft)' },
  rolled_back: { label: '已补偿回滚', color: 'var(--st-cancelled)', bg: 'var(--st-cancelled-soft)' },
  execution_failed: { label: '执行失败（已补偿）', color: 'var(--st-failed)', bg: 'var(--st-failed-soft)' },
  execution_unknown: { label: '执行结果待核实', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
}

export function formatDecisionMetric(value: number | undefined | null, fmt?: string, unit?: string): string {
  if (value == null || Number.isNaN(Number(value))) return '—'
  const n = Number(value)
  if (fmt === 'percent') return `${(n * 100).toFixed(1)}%`
  if (fmt === 'currency_cny') return `¥${n.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`
  if (fmt === 'days') return `${n.toFixed(1).replace(/\.0$/, '')} 天`
  const formatted = Math.abs(n) >= 100
    ? n.toLocaleString('zh-CN', { maximumFractionDigits: 1 })
    : Number.isInteger(n)
      ? n.toLocaleString('zh-CN')
      : n.toFixed(3).replace(/\.?0+$/, '')
  const cleanUnit = (unit ?? '').trim()
  if (cleanUnit && cleanUnit !== '比例') return `${formatted} ${cleanUnit}`
  return formatted
}

export function formatAssumptionValue(value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'number') {
    return Number.isInteger(value) ? String(value) : value.toFixed(4).replace(/\.?0+$/, '')
  }
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'string') return value
  if (Array.isArray(value)) return value.map((v) => formatAssumptionValue(v)).join('、')
  if (typeof value === 'object') {
    const obj = value as Record<string, unknown>
    if (obj.kind === 'normal' && obj.mean !== undefined && obj.std !== undefined) {
      return `正态分布（μ=${obj.mean}，σ=${obj.std}）`
    }
    if (obj.kind === 'uniform' && obj.low !== undefined && obj.high !== undefined) {
      return `均匀分布（${obj.low} 至 ${obj.high}）`
    }
    return Object.entries(obj)
      .map(([k, v]) => `${k}=${formatAssumptionValue(v)}`)
      .join('，')
  }
  return String(value)
}

export function formatMetricDelta(value: number | undefined | null, fmt?: string, unit?: string): string {
  if (value == null || Number.isNaN(Number(value)) || Math.abs(Number(value)) < 1e-9) return '0'
  const n = Number(value)
  const sign = n > 0 ? '+' : ''
  return `${sign}${formatDecisionMetric(n, fmt, unit)}`
}

export const METRIC_LABEL_FALLBACKS: Record<string, { label: string; format?: string }> = {
  gross_margin_rate: { label: '毛利率', format: 'percent' },
  net_profit_cny: { label: '预计净利', format: 'currency_cny' },
  revenue_cny: { label: '预计营收', format: 'currency_cny' },
  total_cost_cny: { label: '预计总成本', format: 'currency_cny' },
  on_time_delivery_rate: { label: '准时交付率', format: 'percent' },
  vip_delay_days: { label: 'VIP 订单延误天数', format: 'days' },
  existing_vip_orders_delay_days: { label: 'VIP 订单延误天数', format: 'days' },
  overtime_hours: { label: '周末加班工时', format: 'number' },
  expected_profit_after_churn_cny: { label: '计入丢单风险期望净利', format: 'currency_cny' },
  cash_released_cny: { label: '释放现金流', format: 'currency_cny' },
  net_recovery_cny: { label: '净回收金额', format: 'currency_cny' },
  recovery_rate: { label: '残值回收率', format: 'percent' },
  inventory_days: { label: '库龄天数', format: 'days' },
}

export function resolveMetricSpecs(output: HarnessDecisionOutput): HarnessDecisionUiMetric[] {
  const declared = output.ui_schema?.primary_metrics
  if (Array.isArray(declared) && declared.length > 0) return declared
  const keys = new Set<string>()
  for (const opt of output.options ?? []) {
    for (const k of Object.keys(opt.projected_metrics ?? {})) keys.add(k)
  }
  return Array.from(keys).slice(0, 6).map((key) => {
    const fb = METRIC_LABEL_FALLBACKS[key]
    return {
      key,
      label: fb?.label ?? key,
      format: fb?.format ?? (key.includes('rate') || key.includes('prob') ? 'percent'
        : key.includes('cny') || key.includes('profit') || key.includes('cost') || key.includes('cash') ? 'currency_cny'
          : key.includes('days') ? 'days' : 'number'),
    }
  })
}

export function formatTtlCountdown(validUntil?: string): { text: string; expired: boolean } {
  if (!validUntil) return { text: '未设置有效期', expired: false }
  const target = Date.parse(validUntil)
  if (!Number.isFinite(target)) return { text: validUntil, expired: false }
  const diffSec = Math.floor((target - Date.now()) / 1000)
  if (diffSec <= 0) return { text: '已过保质期（执行前将触发重算差量核验）', expired: true }
  const h = Math.floor(diffSec / 3600)
  const m = Math.floor((diffSec % 3600) / 60)
  if (h > 0) return { text: `有效期剩余约 ${h} 小时 ${m} 分钟`, expired: false }
  return { text: `有效期剩余约 ${Math.max(1, m)} 分钟`, expired: false }
}

// ---------------------------------------------------------------------------
// 原语 0：七阶段生命周期可视化进度条（DecisionStageStepper）
// ---------------------------------------------------------------------------

const LIFECYCLE_STAGES = [
  { stage: 1, label: '意图界定' },
  { stage: 2, label: '事实校验' },
  { stage: 3, label: '方法准入' },
  { stage: 4, label: '推演压测' },
  { stage: 5, label: '风控封存' },
  { stage: 6, label: '授权执行' },
  { stage: 7, label: '闭环复盘' },
] as const

export function DecisionStageStepper({
  output,
  activeJob,
  hasExecuted,
  hasOutcome,
  onCancelJob,
}: {
  output?: HarnessDecisionOutput | null
  activeJob?: HarnessDecisionJob | null
  hasExecuted?: boolean
  hasOutcome?: boolean
  onCancelJob?: () => void
}) {
  const running = activeJob && (activeJob.status === 'queued' || activeJob.status === 'running')
  const traceByStage = useMemo(() => {
    const map = new Map<number, { status: string; elapsed_ms?: number; detail?: string }>()
    for (const s of output?.stage_trace ?? []) {
      map.set(s.stage, s)
    }
    return map
  }, [output?.stage_trace])

  return (
    <div className="space-y-2 rounded-lg border bg-panel p-3 text-2xs" data-decision-stage-stepper="">
      {running && activeJob && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b pb-2">
          <div className="flex min-w-0 items-center gap-2">
            <Spinner size={13} />
            <span className="font-medium text-fg">{activeJob.phase || '正在后台执行七阶段决策推演…'}</span>
            <span className="tnum rounded bg-[var(--st-running-soft)] px-1.5 py-0.5 font-medium text-[var(--st-running)]">
              {activeJob.progress_pct}%
            </span>
          </div>
          <div className="flex items-center gap-2">
            <span className="text-faint">后台独立运行，刷新或切页不中断</span>
            {onCancelJob && (
              <button type="button" className="btn btn-xs btn-ghost text-[var(--st-failed)]" onClick={onCancelJob}>
                <Square size={10} aria-hidden /> 取消任务
              </button>
            )}
          </div>
        </div>
      )}

      <ol className="grid grid-cols-2 gap-1.5 sm:grid-cols-4 lg:grid-cols-7" aria-label="企业决策七阶段状态机">
        {LIFECYCLE_STAGES.map(({ stage, label }) => {
          let state: 'done' | 'active' | 'blocked' | 'idle' = 'idle'
          const tr = traceByStage.get(stage)
          if (running && activeJob) {
            if (stage < activeJob.stage) state = 'done'
            else if (stage === activeJob.stage || (activeJob.stage === 0 && stage === 1)) state = 'active'
          } else if (output) {
            if (stage <= 5) {
              if (tr?.status === 'passed') state = 'done'
              else if (tr?.status === 'blocked') state = 'blocked'
              else if (output.status === 'RECOMMENDED') state = 'done'
            } else if (stage === 6) {
              state = hasExecuted ? 'done' : output.status === 'RECOMMENDED' ? 'active' : 'idle'
            } else if (stage === 7) {
              state = hasOutcome ? 'done' : hasExecuted ? 'active' : 'idle'
            }
          }
          const color =
            state === 'done' ? 'var(--st-done)'
              : state === 'blocked' ? 'var(--st-failed)'
                : state === 'active' ? 'var(--st-running)'
                  : 'var(--text-faint)'
          const bg =
            state === 'done' ? 'var(--st-done-soft)'
              : state === 'blocked' ? 'var(--st-failed-soft)'
                : state === 'active' ? 'var(--st-running-soft)'
                  : 'var(--bg)'

          return (
            <li
              key={stage}
              className="flex items-center gap-1.5 rounded-md border px-2 py-1.5"
              style={{ borderColor: state === 'idle' ? 'var(--border)' : color, background: bg }}
              title={tr?.detail || `第 ${stage} 阶段：${label}`}
            >
              <span
                className="tnum flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-2xs font-semibold"
                style={{ color: state === 'idle' ? 'var(--text-faint)' : color }}
              >
                {state === 'done' ? <Check size={11} aria-hidden /> : state === 'active' && running ? <Spinner size={10} /> : stage}
              </span>
              <div className="min-w-0 flex-1">
                <div className="truncate font-medium" style={{ color: state === 'idle' ? 'var(--text-dim)' : 'var(--text)' }}>
                  {label}
                </div>
                {tr?.elapsed_ms != null && tr.elapsed_ms > 0 && (
                  <div className="tnum text-faint">{tr.elapsed_ms} ms</div>
                )}
              </div>
            </li>
          )
        })}
      </ol>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 原语 1：方案权衡矩阵（OptionComparisonMatrix）
// ---------------------------------------------------------------------------

export function OptionComparisonMatrix({
  output,
  baselineOutput = null,
  selectedOptionId,
  onSelectOption,
  selectable = true,
  compact = false,
}: {
  output: HarnessDecisionOutput
  baselineOutput?: HarnessDecisionOutput | null
  selectedOptionId: string | null
  onSelectOption?: (optionId: string) => void
  selectable?: boolean
  compact?: boolean
}) {
  const metrics = useMemo(() => resolveMetricSpecs(output), [output])
  const breachMap = output.simulation_summary?.breach_probability_by_option ?? {}
  const pctMap = output.simulation_summary?.percentiles_by_option ?? {}
  const prevByOptId = useMemo(() => {
    const m = new Map<string, HarnessDecisionOption>()
    for (const o of baselineOutput?.options ?? []) m.set(o.option_id, o)
    return m
  }, [baselineOutput])

  if (!output.options || output.options.length === 0) {
    return (
      <div className="rounded-lg border border-dashed bg-bg p-3 text-xs text-faint">
        当前评估未产出候选方案（状态：{DECISION_STATUS_META[output.status]?.label ?? output.status}）。
      </div>
    )
  }

  return (
    <div
      tabIndex={0}
      role="region"
      aria-label="候选决策方案对比矩阵"
      className="overflow-x-auto rounded-lg border bg-panel focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
      data-decision-options-matrix=""
    >
      <table className="w-full min-w-[640px] border-separate border-spacing-0 text-left text-xs">
        <thead className="sticky top-0 z-10 bg-elev text-2xs text-dim">
          <tr>
            {selectable && <th scope="col" className="w-9 border-b px-2.5 py-2 text-center">选定</th>}
            <th scope="col" className="border-b px-3 py-2 font-medium">候选方案</th>
            <th scope="col" className="border-b px-2.5 py-2 font-medium">约束可行性</th>
            {metrics.map((m) => (
              <th key={m.key} scope="col" className="border-b px-2.5 py-2 text-right font-medium">
                {m.label}
              </th>
            ))}
            {Object.keys(breachMap).length > 0 && (
              <th scope="col" className="border-b px-2.5 py-2 text-right font-medium">压测违约率</th>
            )}
            {!compact && <th scope="col" className="border-b px-3 py-2 font-medium">关键利弊权衡</th>}
          </tr>
        </thead>
        <tbody className="divide-y">
          {output.options.map((opt: HarnessDecisionOption) => {
            const isRecommended = output.recommended_option_id === opt.option_id
            const isSelected = selectedOptionId === opt.option_id
            const breach = breachMap[opt.option_id]
            return (
              <tr
                key={opt.option_id}
                data-decision-option-row={opt.option_id}
                className={clsx(
                  'transition-colors',
                  isSelected ? 'bg-accent-soft/40' : 'hover:bg-hover/60',
                  !opt.feasible && 'opacity-80',
                )}
              >
                {selectable && (
                  <td className="px-2.5 py-2.5 text-center align-top">
                    <input
                      type="radio"
                      name={`decision-opt-${output.decision_id}`}
                      aria-label={`选择方案 ${opt.option_id}`}
                      className="mt-0.5 accent-[var(--accent)]"
                      checked={isSelected}
                      disabled={!opt.feasible}
                      onChange={() => onSelectOption?.(opt.option_id)}
                    />
                  </td>
                )}
                <th scope="row" className="px-3 py-2.5 align-top font-normal">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="mono font-semibold text-fg">{opt.option_id}</span>
                    {isRecommended && (
                      <span
                        className="rounded px-1.5 py-0.5 text-2xs font-medium"
                        style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                      >
                        系统推荐
                      </span>
                    )}
                    {opt.is_baseline && (
                      <span className="rounded border px-1.5 py-0.5 text-2xs text-dim">
                        不作为基线
                      </span>
                    )}
                    {opt.pareto_rank === 1 && (
                      <span className="rounded border border-[var(--accent)]/40 px-1.5 py-0.5 text-2xs text-[var(--accent)]">
                        最优均衡方案
                      </span>
                    )}
                    {opt.strategy_tag && (
                      <span className="rounded bg-elev px-1.5 py-0.5 text-2xs text-faint">
                        {opt.strategy_tag}
                      </span>
                    )}
                  </div>
                  <div className="mt-1 leading-relaxed text-fg">{opt.summary}</div>
                  {opt.constraint_violations.length > 0 && (
                    <ul className="mt-1.5 space-y-0.5 text-2xs" style={{ color: 'var(--st-failed)' }}>
                      {opt.constraint_violations.map((v, i) => (
                        <li key={i} className="flex items-start gap-1">
                          <Ban size={11} className="mt-0.5 shrink-0" aria-hidden />
                          <span>{v}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </th>
                <td className="px-2.5 py-2.5 align-top whitespace-nowrap">
                  {opt.feasible ? (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--st-done)', background: 'var(--st-done-soft)' }}
                    >
                      <CheckCircle2 size={11} aria-hidden /> 满足硬约束
                    </span>
                  ) : (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-2xs font-medium"
                      style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
                    >
                      <ShieldAlert size={11} aria-hidden /> 突破红线
                    </span>
                  )}
                  {opt.weighted_score != null && (
                    <div className="tnum mt-1 text-2xs text-faint">
                      综合分：{opt.weighted_score.toFixed(3)}
                    </div>
                  )}
                </td>
                {metrics.map((m) => {
                  const val = opt.projected_metrics?.[m.key]
                  const delta = opt.metric_deltas_vs_baseline?.[m.key]
                  const prevVal = prevByOptId.get(opt.option_id)?.projected_metrics?.[m.key]
                  const whatIfChanged = prevVal != null && val != null && Math.abs(Number(val) - Number(prevVal)) > 1e-6
                  const pRange = pctMap[opt.option_id]?.[m.key]
                  return (
                    <td key={m.key} className="tnum px-2.5 py-2.5 text-right align-top whitespace-nowrap">
                      <div className="font-medium text-fg">{formatDecisionMetric(val, m.format, m.unit)}</div>
                      {whatIfChanged && (
                        <div className="text-2xs font-medium text-[var(--accent)]">
                          原 {formatDecisionMetric(prevVal, m.format, m.unit)}
                        </div>
                      )}
                      {!whatIfChanged && !opt.is_baseline && delta != null && Math.abs(delta) > 1e-9 && (
                        <div className="text-2xs text-faint">
                          对比基线 {formatMetricDelta(delta, m.format, m.unit)}
                        </div>
                      )}
                      {!compact && pRange && pRange.p10 != null && pRange.p90 != null && (
                        <div className="text-2xs text-faint" title="压力测试 P10 至 P90 置信区间">
                          区间 {formatDecisionMetric(pRange.p10, m.format, m.unit)}～{formatDecisionMetric(pRange.p90, m.format, m.unit)}
                        </div>
                      )}
                    </td>
                  )
                })}
                {Object.keys(breachMap).length > 0 && (
                  <td className="tnum px-2.5 py-2.5 text-right align-top whitespace-nowrap">
                    {breach != null ? (
                      <span
                        className="rounded px-1.5 py-0.5 text-2xs font-medium"
                        style={{
                          color: breach > 0.25 ? 'var(--st-failed)' : breach > 0.08 ? 'var(--st-waiting)' : 'var(--st-done)',
                          background: breach > 0.25 ? 'var(--st-failed-soft)' : breach > 0.08 ? 'var(--st-waiting-soft)' : 'var(--st-done-soft)',
                        }}
                      >
                        {(breach * 100).toFixed(1)}%
                      </span>
                    ) : (
                      <span className="text-faint">—</span>
                    )}
                  </td>
                )}
                {!compact && (
                  <td className="px-3 py-2.5 align-top text-2xs leading-relaxed text-dim">
                    {opt.trade_offs.length > 0 ? (
                      <ul className="space-y-0.5">
                        {opt.trade_offs.map((t, idx) => (
                          <li key={idx}>· {t}</li>
                        ))}
                      </ul>
                    ) : (
                      <span className="text-faint">无额外副作用说明</span>
                    )}
                  </td>
                )}
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 原语 2：约束、跨决策竞争与自检徽章（ConstraintBadges）
// ---------------------------------------------------------------------------

export function ConstraintBadges({ output }: { output: HarnessDecisionOutput }) {
  const preflightPassed = output.preflight_checks.filter((p) => p.passed).length
  const preflightTotal = output.preflight_checks.length
  const allPreflightOk = preflightTotal > 0 && preflightPassed === preflightTotal
  const ttl = formatTtlCountdown(output.valid_until)

  return (
    <div className="space-y-2" data-decision-constraint-badges="">
      <div className="flex flex-wrap items-center gap-1.5 text-2xs">
        <span
          className="inline-flex items-center gap-1 rounded border px-2 py-0.5 font-medium"
          style={{
            color: allPreflightOk ? 'var(--st-done)' : 'var(--st-failed)',
            background: allPreflightOk ? 'var(--st-done-soft)' : 'var(--st-failed-soft)',
            borderColor: 'transparent',
          }}
        >
          <ShieldCheck size={11} aria-hidden />
          发前六项自检 {preflightPassed}/{preflightTotal}
        </span>
        <span
          className="inline-flex items-center gap-1 rounded border px-2 py-0.5"
          style={{
            color: ttl.expired ? 'var(--st-failed)' : 'var(--text-dim)',
            background: ttl.expired ? 'var(--st-failed-soft)' : 'var(--bg-elev)',
          }}
        >
          <Clock size={11} aria-hidden />
          {ttl.text}
        </span>
        {output.shadow_mode && (
          <span
            className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium"
            style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
          >
            影子演练模式（不触发真实写入）
          </span>
        )}
        {output.fact_fingerprint && (
          <span className="mono rounded border bg-elev px-2 py-0.5 text-faint" title="输入事实快照指纹，用于执行前防漂移核验">
            指纹 {output.fact_fingerprint.slice(0, 12)}
          </span>
        )}
      </div>

      {output.contention_warnings.length > 0 && (
        <div
          role="alert"
          className="space-y-1 rounded-lg border p-2.5 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
            background: 'var(--st-waiting-soft)',
          }}
          data-decision-contention-banner=""
        >
          <div className="flex items-center gap-1.5 font-medium" style={{ color: 'var(--st-waiting)' }}>
            <AlertTriangle size={13} aria-hidden />
            跨决策共享资源竞争告警（{output.contention_warnings.length} 项）
          </div>
          <ul className="space-y-1 text-fg">
            {output.contention_warnings.map((w, idx) => (
              <li key={idx} className="leading-relaxed">
                <span className="mono font-medium">{w.resource_key}</span>：{w.message}
                {w.competing_decision_ids.length > 0 && (
                  <span className="ml-1 text-dim">
                    （竞争决策：{w.competing_decision_ids.join('、')}）
                  </span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// 原语 3：可追溯证据、7 阶段闸门与防篡改证明抽屉（DecisionEvidenceDrawer）
// ---------------------------------------------------------------------------

export function DecisionEvidenceDrawer({
  output,
  defaultOpen = false,
  canAccessProof = true,
}: {
  output: HarnessDecisionOutput
  defaultOpen?: boolean
  canAccessProof?: boolean
}) {
  const [verifying, setVerifying] = useState(false)
  const [verifyMsg, setVerifyMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [downloading, setDownloading] = useState(false)

  const handleVerify = async () => {
    if (!output.run_id) return
    setVerifying(true)
    setVerifyMsg(null)
    try {
      const res = await api.harness.verifyRun(output.run_id)
      setVerifyMsg({
        ok: Boolean(res.ok),
        text: res.ok ? `哈希封存核验通过（工件 ${res.artifacts_total ?? 0} 份完整）` : '封存校验发现异常，请下载证明包核查',
      })
    } catch (e) {
      toast.error(e)
    } finally {
      setVerifying(false)
    }
  }

  const handleDownloadProof = async () => {
    if (!output.run_id) return
    setDownloading(true)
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
      setDownloading(false)
    }
  }

  return (
    <details
      open={defaultOpen}
      className="rounded-lg border bg-panel p-3 text-xs"
      data-decision-evidence-drawer=""
    >
      <summary className="flex cursor-pointer list-none items-center justify-between gap-2 select-none">
        <span className="inline-flex items-center gap-1.5 font-medium text-fg">
          <FileCheck2 size={14} className="text-[var(--accent)]" aria-hidden />
          证据溯源链与七阶段门禁轨迹（{output.evidence_refs.length} 条事实证据 · {output.stage_trace.length} 个阶段）
        </span>
        <span className="text-2xs text-faint">点击展开或收起</span>
      </summary>

      <div className="mt-3 space-y-3 border-t pt-3">
        {output.run_id && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-2.5 py-2 text-2xs">
            <div className="min-w-0 space-y-0.5">
              <div className="font-medium text-fg">防篡改封存凭证</div>
              <div className="mono truncate text-faint">
                运行号：{output.run_id}
                {output.manifest_hash ? ` · 摘要：${output.manifest_hash.slice(0, 16)}…` : ''}
              </div>
              {verifyMsg && (
                <div className={verifyMsg.ok ? 'text-[var(--st-done)]' : 'text-[var(--st-failed)]'}>
                  {verifyMsg.text}
                </div>
              )}
            </div>
            {canAccessProof && (
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={verifying}
                  onClick={() => void handleVerify()}
                >
                  {verifying ? <Spinner size={11} /> : <ShieldCheck size={11} aria-hidden />} 核验封存
                </button>
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={downloading}
                  onClick={() => void handleDownloadProof()}
                >
                  {downloading ? <Spinner size={11} /> : <Download size={11} aria-hidden />} 下载证明包
                </button>
                <a
                  href={api.harness.runBundleUrl(output.run_id)}
                  target="_blank"
                  rel="noreferrer"
                  className="btn btn-xs btn-ghost"
                >
                  <ExternalLink size={11} aria-hidden /> 离线审计页
                </a>
              </div>
            )}
          </div>
        )}

        <div className="space-y-1.5">
          <div className="text-2xs font-medium text-dim">关键事实与计算口径证据</div>
          {output.evidence_refs.length === 0 ? (
            <div className="text-2xs text-faint">暂无已绑定的外部事实证据条目。</div>
          ) : (
            <div className="space-y-1.5">
              {output.evidence_refs.map((ev, idx) => {
                const grade = CAUSAL_GRADE_LABEL[ev.causal_grade ?? 'deterministic_formula']
                return (
                  <div key={idx} className="rounded border bg-bg p-2 text-2xs">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <span className="font-medium text-fg">{ev.claim}</span>
                      <span
                        className="rounded border px-1.5 py-0.5 text-2xs"
                        style={{ color: grade?.color ?? 'var(--text-dim)' }}
                      >
                        {grade?.label ?? ev.causal_grade}
                      </span>
                    </div>
                    <div className="mono mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-faint">
                      <span>来源：{ev.source}</span>
                      <span>截点：{formatDateTime(ev.snapshot_time) || ev.snapshot_time}</span>
                      {ev.formula_or_query && <span>口径：{ev.formula_or_query}</span>}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>

        <div className="grid gap-3 md:grid-cols-2">
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">状态机阶段门禁轨迹</div>
            <ol className="space-y-1">
              {output.stage_trace.map((st, idx) => (
                <li key={idx} className="flex items-start justify-between gap-2 rounded border bg-bg px-2 py-1.5 text-2xs">
                  <div className="min-w-0">
                    <span className="font-medium text-fg">
                      第 {st.stage} 阶段 · {st.name}
                    </span>
                    {st.detail && <div className="mt-0.5 text-faint">{st.detail}</div>}
                  </div>
                  <span
                    className="shrink-0 rounded px-1.5 py-0.5 font-medium"
                    style={{
                      color: st.status === 'passed' ? 'var(--st-done)' : st.status === 'blocked' ? 'var(--st-failed)' : 'var(--text-faint)',
                      background: st.status === 'passed' ? 'var(--st-done-soft)' : st.status === 'blocked' ? 'var(--st-failed-soft)' : 'var(--st-idle-soft)',
                    }}
                  >
                    {st.status === 'passed' ? '通过' : st.status === 'blocked' ? '拦截' : '跳过'}
                  </span>
                </li>
              ))}
            </ol>
          </div>

          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">发前六项硬约束自检</div>
            <ol className="space-y-1">
              {output.preflight_checks.map((ck) => (
                <li key={ck.item} className="flex items-start gap-1.5 rounded border bg-bg px-2 py-1.5 text-2xs">
                  {ck.passed ? (
                    <CheckCircle2 size={12} className="mt-0.5 shrink-0 text-[var(--st-done)]" aria-hidden />
                  ) : (
                    <AlertCircle size={12} className="mt-0.5 shrink-0 text-[var(--st-failed)]" aria-hidden />
                  )}
                  <span className="text-dim">
                    {ck.item}. {ck.message}
                  </span>
                </li>
              ))}
            </ol>
          </div>
        </div>
      </div>
    </details>
  )
}

// ---------------------------------------------------------------------------
// 原语 4：假设清单（AssumptionList）
// ---------------------------------------------------------------------------

export function AssumptionList({ output }: { output: HarnessDecisionOutput }) {
  if (!output.assumptions || output.assumptions.length === 0) return null
  return (
    <div className="rounded-lg border bg-panel p-3 text-xs" data-decision-assumptions="">
      <div className="mb-2 flex items-center justify-between gap-2">
        <span className="font-medium text-fg">前置业务假设清单</span>
        <span className="text-2xs text-faint">数据截止：{formatDateTime(output.as_of_timestamp) || output.as_of_timestamp}</span>
      </div>
      <div className="grid gap-1.5 sm:grid-cols-2">
        {output.assumptions.map((a) => {
          const grade = CAUSAL_GRADE_LABEL[a.causal_grade ?? 'explicit_assumption']
          return (
            <div key={a.key} className="rounded border bg-bg px-2.5 py-2 text-2xs">
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium text-fg">{a.label || a.key}</span>
                <span className="mono font-semibold text-fg">{formatAssumptionValue(a.value)}</span>
              </div>
              <div className="mt-0.5 flex items-center justify-between gap-2 text-faint">
                <span>{a.note || a.key}</span>
                <span style={{ color: grade?.color }}>{grade?.label}</span>
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 原语 5：What-If 实时假设滑块（WhatIfControls）
// ---------------------------------------------------------------------------

export function WhatIfControls({
  output,
  method = null,
  busy,
  onSimulate,
}: {
  output: HarnessDecisionOutput
  method?: HarnessDecisionMethod | null
  busy?: boolean
  onSimulate: (payload: {
    assumptions_override: Record<string, number>
    policy_overrides?: Record<string, number>
  }) => void
}) {
  const editableAssumptions = useMemo(
    () =>
      (output.assumptions ?? []).filter(
        (a) => a.editable !== false && typeof a.value === 'number' && Array.isArray(a.range) && a.range.length === 2,
      ),
    [output.assumptions],
  )
  const policyFields = useMemo(() => {
    const activeMetricKeys = new Set<string>()
    for (const o of output.options ?? []) {
      for (const k of Object.keys(o.projected_metrics ?? {})) activeMetricKeys.add(k)
    }
    return (method?.policy_schema ?? [])
      .filter((pf) => {
        if ((pf.key === 'min_margin_rate' || pf.key === 'min_margin') && !activeMetricKeys.has('margin_rate') && !activeMetricKeys.has('gross_margin_rate')) {
          return false
        }
        return true
      })
      .slice(0, 2)
  }, [method, output.options])
  const [draftValues, setDraftValues] = useState<Record<string, number>>({})
  const [policyDrafts, setPolicyDrafts] = useState<Record<string, string>>({})

  useEffect(() => {
    setDraftValues({})
    setPolicyDrafts({})
  }, [output.decision_id])

  const currentVal = (key: string, fallback: number) =>
    draftValues[key] !== undefined ? draftValues[key] : fallback

  if (editableAssumptions.length === 0 && policyFields.length === 0) return null

  const runSim = () => {
    const overrides: Record<string, number> = {}
    for (const a of editableAssumptions) {
      overrides[a.key] = currentVal(a.key, Number(a.value))
    }
    const policyOverrides: Record<string, number> = {}
    for (const pf of policyFields) {
      const raw = (policyDrafts[pf.key] ?? '').trim()
      if (raw !== '' && Number.isFinite(Number(raw))) {
        policyOverrides[pf.key] = pf.type === 'percent' ? Number(raw) / 100 : Number(raw)
      }
    }
    onSimulate({
      assumptions_override: overrides,
      ...(Object.keys(policyOverrides).length ? { policy_overrides: policyOverrides } : {}),
    })
  }

  return (
    <div className="space-y-2.5 rounded-lg border bg-panel p-3 text-xs" data-decision-whatif="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1.5 font-medium text-fg">
          <SlidersHorizontal size={13} className="text-[var(--accent)]" aria-hidden />
          参数假设试算条（调整假设与红线实时重算）
        </span>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            disabled={busy}
            onClick={() => {
              setDraftValues({})
              setPolicyDrafts({})
            }}
          >
            <RotateCcw size={11} aria-hidden /> 复位
          </button>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={busy}
            onClick={runSim}
            data-decision-simulate-run=""
          >
            {busy ? <Spinner size={11} /> : <Sparkles size={11} aria-hidden />} 重新推演
          </button>
        </div>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        {editableAssumptions.map((a) => {
          const [min, max] = a.range as [number, number]
          const step = max - min <= 1 ? 0.01 : max - min <= 10 ? 0.1 : 1
          const val = currentVal(a.key, Number(a.value))
          const asPercent = a.key.includes('shock') || a.key.endsWith('_pct') || a.key.endsWith('_rate') || (min >= -1 && max <= 1 && max - min <= 1.5)
          const fmtSliderVal = (v: number) =>
            asPercent
              ? `${v > 0 ? '+' : ''}${Math.round(v * 100)}%`
              : Number(v).toFixed(step < 0.1 ? 2 : step < 1 ? 1 : 0)
          return (
            <label key={a.key} className="block space-y-1 rounded border bg-bg p-2 text-2xs">
              <div className="flex items-center justify-between gap-1">
                <span className="font-medium text-fg">{a.label || a.key}</span>
                <span className="mono tnum font-semibold text-[var(--accent)]">
                  {fmtSliderVal(val)}
                </span>
              </div>
              <input
                type="range"
                min={min}
                max={max}
                step={step}
                value={val}
                aria-label={a.label || a.key}
                className="w-full cursor-pointer accent-[var(--accent)]"
                onChange={(e) => setDraftValues((prev) => ({ ...prev, [a.key]: Number(e.target.value) }))}
              />
              <div className="tnum flex justify-between text-faint">
                <span>{fmtSliderVal(min)}</span>
                <span>{fmtSliderVal(max)}</span>
              </div>
            </label>
          )
        })}

        {policyFields.map((pf) => {
          const defaultHint =
            pf.default != null
              ? pf.type === 'percent'
                ? `默认 ${(Number(pf.default) * 100).toFixed(0)}%`
                : `默认 ${String(pf.default)}${pf.unit || ''}`
              : '可选'
          return (
            <label key={pf.key} className="block space-y-1 rounded border bg-bg p-2 text-2xs">
              <div className="flex items-center justify-between gap-1">
                <span className="font-medium text-fg">
                  {pf.label}{pf.unit ? `（${pf.unit}）` : ''}
                </span>
                <span className="text-faint">{defaultHint}</span>
              </div>
              <input
                type="number"
                step={pf.type === 'percent' ? 0.5 : (pf.step ?? 1)}
                placeholder={defaultHint}
                value={policyDrafts[pf.key] ?? ''}
                onChange={(e) => setPolicyDrafts((prev) => ({ ...prev, [pf.key]: e.target.value }))}
                className="field mono text-xs"
              />
            </label>
          )
        })}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 原语 6：分级治理与签批执行条（GovernanceActionBar）
// ---------------------------------------------------------------------------

export function GovernanceActionBar({
  output,
  selectedOptionId,
  execResult,
  busy,
  onExecute,
  onRollback,
  defaultShadow,
}: {
  output: HarnessDecisionOutput
  selectedOptionId: string | null
  execResult: HarnessDecisionExecutionResult | null
  busy?: boolean
  onExecute: (payload: {
    option_id: string
    approved: boolean
    environment: 'simulated' | 'test' | 'prod'
    shadow: boolean
    override_reason_code?: OverrideReasonCode
    override_note?: string
    acknowledge_stale_diff?: boolean
    acknowledge_contention?: boolean
  }) => void
  onRollback?: (payload: { reason: string; environment: 'simulated' | 'test' | 'prod' }) => void
  defaultShadow?: boolean
}) {
  const [environment, setEnvironment] = useState<'simulated' | 'test' | 'prod'>('simulated')
  const [shadow, setShadow] = useState<boolean>(Boolean(defaultShadow ?? output.shadow_mode))
  const [overrideReason, setOverrideReason] = useState<OverrideReasonCode | ''>('')
  const [overrideNote, setOverrideNote] = useState('')
  const [ackStale, setAckStale] = useState(false)
  const [ackContention, setAckContention] = useState(false)

  const selectedOption = output.options.find((o) => o.option_id === selectedOptionId) ?? null
  const isOverride = Boolean(
    selectedOptionId && output.recommended_option_id && selectedOptionId !== output.recommended_option_id,
  )
  const autoMeta = AUTONOMY_META[output.autonomy_level] ?? AUTONOMY_META.L2
  const canSubmit =
    output.status === 'RECOMMENDED'
    && Boolean(selectedOption?.feasible)
    && (!isOverride || Boolean(overrideReason))
    && output.autonomy_level !== 'L1'
    && output.autonomy_level !== 'L4'

  const metricSpecs = useMemo(() => resolveMetricSpecs(output), [output])
  const metricByKey = useMemo(() => new Map(metricSpecs.map((m) => [m.key, m])), [metricSpecs])

  const triggerExec = async (approved: boolean) => {
    if (!selectedOptionId) return
    if (approved && environment === 'prod' && !shadow) {
      const ok = await confirmDialog({
        title: '确认执行生产环境写回？',
        body: `将按方案「${selectedOptionId}」触发生产环境写回动作，并写入审计日志。`,
        confirmLabel: '确认执行写回',
        danger: true,
      })
      if (!ok) return
    }
    onExecute({
      option_id: selectedOptionId,
      approved,
      environment,
      shadow,
      ...(isOverride && overrideReason ? { override_reason_code: overrideReason } : {}),
      ...(overrideNote.trim() ? { override_note: overrideNote.trim() } : {}),
      acknowledge_stale_diff: ackStale,
      acknowledge_contention: ackContention,
    })
  }

  return (
    <div className="space-y-3 rounded-lg border bg-panel p-3.5 text-xs" data-decision-governance-bar="">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="space-y-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="rounded bg-accent-soft px-1.5 py-0.5 font-mono text-2xs font-semibold text-[var(--accent)]">
              {autoMeta.badge} · {autoMeta.label}
            </span>
            <span className="font-medium text-fg">
              审批与执行治理（{output.required_approver_role || '业务负责人'}）
            </span>
          </div>
          <p className="text-2xs text-dim">{autoMeta.hint}</p>
        </div>
        <details className="rounded border bg-bg px-2 py-1 text-2xs">
          <summary className="cursor-pointer select-none text-dim">
            执行设置：{shadow ? '影子演练留痕' : environment === 'prod' ? '生产写回' : environment === 'test' ? '测试环境' : '演练模拟'}
          </summary>
          <div className="mt-2 flex flex-wrap items-center gap-2 border-t pt-2">
            <label className="inline-flex items-center gap-1 text-dim">
              <span className="shrink-0">执行环境：</span>
              <select
                className="field w-auto shrink-0 py-1 text-2xs"
                value={environment}
                onChange={(e) => setEnvironment(e.target.value as 'simulated' | 'test' | 'prod')}
              >
                <option value="simulated">演练环境（不触发外部写回）</option>
                <option value="test">测试环境</option>
                <option value="prod">生产环境</option>
              </select>
            </label>
            <label className="inline-flex items-center gap-1 text-dim">
              <input
                type="checkbox"
                className="accent-[var(--accent)]"
                checked={shadow}
                onChange={(e) => setShadow(e.target.checked)}
              />
              <span>影子模式留痕</span>
            </label>
          </div>
        </details>
      </div>

      {selectedOption && selectedOption.action_plan.length > 0 && (
        <div className="rounded border bg-bg p-2.5 text-2xs">
          <div className="mb-1 font-medium text-dim">待执行业务动作清单（{selectedOption.option_id}）</div>
          <ul className="space-y-1">
            {selectedOption.action_plan.map((step, i) => (
              <li key={i} className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-fg">
                  <span className="mono font-medium">{step.capability}</span>
                  {step.description ? ` · ${step.description}` : ''}
                </span>
                {step.rollback_capability && (
                  <span className="mono text-faint">回滚：{step.rollback_capability}</span>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {output.rollback_or_followup && (
        <div className="flex items-start gap-1.5 text-2xs text-dim">
          <Info size={12} className="mt-0.5 shrink-0 text-[var(--accent)]" aria-hidden />
          <span>回滚与后续追踪预案：{output.rollback_or_followup}</span>
        </div>
      )}

      {isOverride && (
        <div
          className="space-y-2 rounded-md border p-2.5 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
            background: 'var(--st-waiting-soft)',
          }}
          data-decision-override-box=""
        >
          <div className="font-medium" style={{ color: 'var(--st-waiting)' }}>
            你已改选非系统推荐方案（{output.recommended_option_id} → {selectedOptionId}），请登记结构化改选原因用于闭环校准：
          </div>
          <div className="grid gap-2 sm:grid-cols-2">
            <select
              className="field text-xs"
              aria-label="改选原因分类"
              value={overrideReason}
              onChange={(e) => setOverrideReason(e.target.value as OverrideReasonCode)}
            >
              <option value="">请选择改选原因…</option>
              {OVERRIDE_REASONS.map((r) => (
                <option key={r.code} value={r.code}>
                  {r.label}
                </option>
              ))}
            </select>
            <input
              className="field text-xs"
              placeholder="补充业务判断说明（可选）"
              value={overrideNote}
              onChange={(e) => setOverrideNote(e.target.value)}
            />
          </div>
        </div>
      )}

      {execResult && (
        <div
          className="space-y-2 rounded-md border p-2.5 text-2xs"
          style={{
            borderColor: 'var(--border-strong)',
            background: EXECUTION_STATE_META[execResult.state]?.bg ?? 'var(--bg-elev)',
          }}
          data-decision-exec-result={execResult.state}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold" style={{ color: EXECUTION_STATE_META[execResult.state]?.color }}>
              {EXECUTION_STATE_META[execResult.state]?.label ?? execResult.state}
            </span>
            {execResult.task_id && (
              <Link to={`/apps/inbox/${encodeURIComponent(execResult.task_id)}`} className="font-medium text-[var(--accent)] hover:underline">
                打开审批待办单 →
              </Link>
            )}
          </div>
          <p className="leading-relaxed text-fg">{execResult.message}</p>

          {(execResult.action_receipts ?? []).length > 0 && (
            <div className="space-y-1 rounded border bg-panel p-2 text-2xs" data-decision-action-receipts="">
              <div className="font-medium text-fg">动作执行回执明细（真实连接状态透明展示）：</div>
              {execResult.action_receipts.map((rcpt, idx) => {
                const cmode = String(rcpt.connector_mode ?? '')
                const modeLabel =
                  cmode === 'live_capability'
                    ? '外部系统接口已写回'
                    : cmode === 'ledger_only'
                      ? '仅内部签批留痕（未对接外部接口，需线下执行）'
                      : cmode === 'simulated'
                        ? '演练模拟（未写回外部）'
                        : cmode || String(rcpt.state ?? '')
                const modeColor =
                  cmode === 'live_capability'
                    ? 'var(--st-done)'
                    : cmode === 'ledger_only'
                      ? 'var(--st-waiting)'
                      : 'var(--text-dim)'
                return (
                  <div key={idx} className="flex flex-wrap items-center justify-between gap-2 border-t pt-1 first:border-t-0 first:pt-0">
                    <span className="text-fg">
                      {String(rcpt.summary || rcpt.capability || `动作 #${idx + 1}`)}
                    </span>
                    <span className="rounded border px-1.5 py-0.5 font-medium" style={{ color: modeColor }}>
                      {modeLabel}
                    </span>
                  </div>
                )
              })}
            </div>
          )}

          {execResult.stale_diff && (
            <div className="space-y-1.5 rounded border bg-panel p-2">
              <div className="font-medium" style={{ color: 'var(--st-failed)' }}>
                保质期或数据漂移差量报告：{execResult.stale_diff.summary}
              </div>
              {Object.keys(execResult.stale_diff.metric_diffs ?? {}).length > 0 && (
                <div className="tnum flex flex-wrap gap-3 text-dim">
                  {Object.entries(execResult.stale_diff.metric_diffs).map(([k, d]) => {
                    const spec = metricByKey.get(k)
                    const beforeVal = d.evaluated ?? d.before
                    const afterVal = d.live ?? d.after
                    return (
                      <span key={k}>
                        {spec?.label || METRIC_LABEL_FALLBACKS[k]?.label || k}：{formatDecisionMetric(beforeVal, spec?.format ?? METRIC_LABEL_FALLBACKS[k]?.format)} → {formatDecisionMetric(afterVal, spec?.format ?? METRIC_LABEL_FALLBACKS[k]?.format)}
                      </span>
                    )
                  })}
                </div>
              )}
              <label className="inline-flex items-center gap-1.5 text-fg">
                <input
                  type="checkbox"
                  className="accent-[var(--accent)]"
                  checked={ackStale}
                  onChange={(e) => setAckStale(e.target.checked)}
                />
                <span>我已复核上述重算差量，确认仍继续执行</span>
              </label>
            </div>
          )}

          {execResult.state === 'blocked_contention' && (
            <label className="inline-flex items-center gap-1.5 text-fg">
              <input
                type="checkbox"
                className="accent-[var(--accent)]"
                checked={ackContention}
                onChange={(e) => setAckContention(e.target.checked)}
              />
              <span>我已知晓跨决策资源竞争冲突，确认强制覆盖预占执行</span>
            </label>
          )}
        </div>
      )}

      {output.governance_tier === 'sandbox' && (
        <div
          className="flex items-start gap-2 rounded-md border px-3 py-2 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--st-waiting) 50%, var(--border))',
            background: 'var(--st-waiting-soft)',
          }}
          data-decision-sandbox-lock-banner=""
        >
          <AlertTriangle size={13} className="mt-0.5 shrink-0 text-[var(--st-waiting)]" aria-hidden />
          <div className="leading-relaxed text-fg">
            <strong>沙盘演练态（已锁定只读参考）</strong>：本决策包含未签认的业务参考假设，系统已自动降级为 L1，禁止发起正式审批或触发外部系统写回。如需正式签批，请返回「推演工作台」核对并勾选签认业务假设后重新推演。
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
        {onRollback
          && execResult
          && !execResult.shadow_mode
          && (execResult.state === 'approved_and_executed' || execResult.state === 'auto_executed_l3') && (
            <button
              type="button"
              className="btn btn-sm btn-ghost text-[var(--st-failed)]"
              disabled={busy}
              data-decision-rollback-btn=""
              onClick={async () => {
                const ok = await confirmDialog({
                  title: '确认补偿回滚已执行的决策？',
                  body: `系统将按逆序触发补偿动作并释放该决策关联的共享资源预占（环境：${environment}）。`,
                  confirmLabel: '确认执行补偿回滚',
                  danger: true,
                })
                if (ok) onRollback({ reason: '审批或业务方发起补偿回滚', environment })
              }}
            >
              撤销并补偿回滚
            </button>
        )}
        {output.governance_tier === 'sandbox' || output.autonomy_level === 'L1' ? (
          <span className="text-2xs text-faint">
            {output.governance_tier === 'sandbox'
              ? '沙盘演练态（L1 仅参考）已禁止正式签批与外部写回。'
              : 'L1 级决策仅做只读推演，不开放自动执行按钮。'}
          </span>
        ) : output.autonomy_level === 'L4' ? (
          <span className="text-2xs text-faint">L4 实时控制回路请由专用低延迟控制器接管。</span>
        ) : (
          <>
            {output.autonomy_level === 'L2' && !shadow && (
              <button
                type="button"
                className="btn btn-sm"
                disabled={busy || !canSubmit}
                onClick={() => void triggerExec(false)}
                data-decision-create-approval=""
              >
                {busy ? <Spinner size={12} /> : <FileCheck2 size={12} aria-hidden />}
                {selectedOption && selectedOption.action_plan.length > 0 ? '发起人工审批待办' : '提交负责人审批'}
              </button>
            )}
            <button
              type="button"
              className="btn btn-sm btn-primary"
              disabled={busy || !canSubmit}
              onClick={() => void triggerExec(true)}
              data-decision-execute-btn=""
            >
              {busy ? <Spinner size={12} /> : <Check size={12} aria-hidden />}
              {shadow
                ? '记录影子演练结论'
                : output.autonomy_level === 'L3'
                  ? '触发 L3 护栏检查并执行'
                  : selectedOption && selectedOption.action_plan.length > 0
                    ? '批准并执行所选方案'
                    : '确认采纳并归档方案'}
            </button>
          </>
        )}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 原语 7：缺数 / 拒答与最小修复卡片（ExceptionStateCard）
// ---------------------------------------------------------------------------

export function ExceptionStateCard({
  output,
  factSchema = [],
  onSupplyMissingFacts,
  onApplyMinimalFix,
  busy,
}: {
  output: HarnessDecisionOutput
  factSchema?: HarnessDecisionFactField[]
  onSupplyMissingFacts?: (supplied: Record<string, unknown>) => void
  onApplyMinimalFix?: (fix: HarnessCounterfactualFix) => void
  busy?: boolean
}) {
  const [inputs, setInputs] = useState<Record<string, string>>({})
  const minimalFixes = output.simulation_summary?.minimal_fixes ?? []
  const fieldMeta = useMemo(() => new Map(factSchema.map((f) => [f.key, f])), [factSchema])

  if (output.status === 'NEEDS_INPUT') {
    const submitFacts = () => {
      if (!onSupplyMissingFacts) return
      const parsed: Record<string, unknown> = {}
      for (const [k, raw] of Object.entries(inputs)) {
        const trimmed = raw.trim()
        if (!trimmed) continue
        const num = Number(trimmed)
        parsed[k] = Number.isFinite(num) ? num : trimmed
      }
      onSupplyMissingFacts(parsed)
    }

    return (
      <div
        className="space-y-3 rounded-lg border p-3.5 text-xs"
        style={{
          borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
          background: 'var(--st-waiting-soft)',
        }}
        data-decision-needs-input=""
      >
        <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-waiting)' }}>
          <AlertTriangle size={14} aria-hidden />
          关键输入数据缺失（共 {output.missing_inputs.length} 项），系统已暂停生成推荐方案
        </div>
        <div className="space-y-2">
          {output.missing_inputs.map((m) => {
            const meta = fieldMeta.get(m.field)
            const displayLabel = meta?.label || m.field
            const unitHint = meta?.unit ? `（${meta.unit}）` : ''
            return (
            <div key={m.field} className="grid items-center gap-2 rounded border bg-panel p-2.5 sm:grid-cols-12">
              <div className="sm:col-span-7">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-semibold text-fg">{displayLabel}{unitHint}</span>
                  {meta?.label && <span className="mono text-2xs text-faint">{m.field}</span>}
                  {m.owner_role && <span className="chip">{m.owner_role}</span>}
                </div>
                <div className="mt-0.5 text-2xs text-dim">{m.reason}</div>
                {m.acquisition_hint && <div className="mt-0.5 text-2xs text-faint">获取途径：{m.acquisition_hint}</div>}
              </div>
              {onSupplyMissingFacts && (
                <div className="sm:col-span-5">
                  <input
                    className="field mono text-xs"
                    placeholder={`填写${displayLabel}${unitHint}…`}
                    aria-label={`补齐字段 ${displayLabel}`}
                    value={inputs[m.field] ?? ''}
                    onChange={(e) => setInputs((prev) => ({ ...prev, [m.field]: e.target.value }))}
                  />
                </div>
              )}
            </div>
            )
          })}
        </div>
        {onSupplyMissingFacts && (
          <div className="flex justify-end">
            <button
              type="button"
              className="btn btn-sm btn-primary"
              disabled={busy || Object.values(inputs).every((v) => !v.trim())}
              onClick={submitFacts}
              data-decision-supply-submit=""
            >
              {busy ? <Spinner size={12} /> : <Check size={12} aria-hidden />} 补齐数据并重新评估
            </button>
          </div>
        )}
      </div>
    )
  }

  if (output.status === 'REFUSED') {
    return (
      <div
        className="space-y-3 rounded-lg border p-3.5 text-xs"
        style={{
          borderColor: 'color-mix(in srgb, var(--st-failed) 45%, var(--border))',
          background: 'var(--st-failed-soft)',
        }}
        data-decision-refused=""
      >
        <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-failed)' }}>
          <ShieldAlert size={14} aria-hidden />
          决策请求已被显式拒答
        </div>
        {output.refusal_reason && <p className="leading-relaxed text-fg">{output.refusal_reason}</p>}

        {minimalFixes.length > 0 && (
          <MinimalFixesPanel fixes={minimalFixes} busy={busy} onApplyMinimalFix={onApplyMinimalFix} />
        )}
      </div>
    )
  }

  if (minimalFixes.length > 0) {
    return (
      <div className="rounded-lg border bg-panel p-3 text-xs" data-decision-minimal-fixes="">
        <MinimalFixesPanel fixes={minimalFixes} busy={busy} onApplyMinimalFix={onApplyMinimalFix} />
      </div>
    )
  }

  return null
}

function MinimalFixesPanel({
  fixes,
  busy,
  onApplyMinimalFix,
}: {
  fixes: HarnessCounterfactualFix[]
  busy?: boolean
  onApplyMinimalFix?: (fix: HarnessCounterfactualFix) => void
}) {
  return (
    <div className="space-y-2 rounded-md border bg-panel p-3">
      <div className="flex items-center gap-1.5 text-2xs font-semibold text-fg">
        <Wrench size={12} className="text-[var(--accent)]" aria-hidden />
        不可行方案最小修复建议（定位可行边界）
      </div>
      <div className="space-y-1.5">
        {fixes.map((fix, idx) => (
          <div
            key={`${fix.option_id}-${fix.variable}-${idx}`}
            className="flex flex-wrap items-center justify-between gap-2 rounded border bg-bg p-2 text-2xs"
          >
            <div className="min-w-0 space-y-0.5">
              <div className="font-medium text-fg">
                <span className="mono">{fix.option_id}</span> · {fix.label || fix.variable}：{fix.current_value} →{' '}
                <span className="font-semibold text-[var(--accent)]">{fix.required_value}</span>
                {fix.delta_pct != null ? `（变动 ${fix.delta_pct > 0 ? '+' : ''}${fix.delta_pct.toFixed(1)}%）` : ''}
              </div>
              <div className="text-dim">{fix.summary}</div>
              <div className="mono text-faint">修复约束：{fix.constraint_repaired}</div>
            </div>
            {onApplyMinimalFix && (
              <button
                type="button"
                className="btn btn-xs btn-primary shrink-0"
                disabled={busy}
                onClick={() => onApplyMinimalFix(fix)}
              >
                套用该修复值重算
              </button>
            )}
          </div>
        ))}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 第三层：行业专属可视化插槽（<DomainVisualSlot>）
// ---------------------------------------------------------------------------

function ManufacturingSensitivityPlugin({ output }: { output: HarnessDecisionOutput }) {
  const metricSpecs = useMemo(() => resolveMetricSpecs(output), [output])
  const metricByKey = useMemo(() => new Map(metricSpecs.map((m) => [m.key, m])), [metricSpecs])
  const rawTornado = output.simulation_summary?.tornado_sensitivity ?? []
  const tornado = useMemo(() => {
    const seen = new Set<string>()
    const deduped = rawTornado.filter((item) => {
      const k = `${item.option_id ?? ''}:${item.variable}:${item.metric ?? ''}`
      if (seen.has(k)) return false
      seen.add(k)
      return true
    })
    const spanOf = (item: NonNullable<HarnessDecisionOutput['simulation_summary']>['tornado_sensitivity'] extends Array<infer U> | undefined ? U : never) =>
      Math.abs(Number(item.impact_span ?? item.swing ?? 0))
    const nonZero = deduped.filter((item) => spanOf(item) > 1e-9)
    const list = nonZero.length > 0 ? nonZero : deduped.slice(0, 3)
    return list.sort((a, b) => spanOf(b) - spanOf(a))
  }, [rawTornado])
  const margins = output.simulation_summary?.safety_margins ?? []
  const assumptionLabelByKey = useMemo(
    () => new Map((output.assumptions ?? []).map((a) => [a.key, a.label || a.key])),
    [output.assumptions],
  )
  const sensitivityGrid = useMemo(() => {
    const raw = output.sensitivity_matrix as Record<string, unknown> | null | undefined
    if (!raw) return null
    if (Array.isArray(raw.cells) && raw.cells.length > 0) {
      const xKey = String(raw.x_param || 'material_cost_pct')
      const yKey = String(raw.y_param || 'weekend_overtime_factor')
      const metricKey = String(raw.metric || metricSpecs[0]?.key || 'gross_margin_rate')
      const metricSpec = metricByKey.get(metricKey) ?? METRIC_LABEL_FALLBACKS[metricKey]
      const cells = raw.cells as Array<Record<string, unknown>>
      const xVals = Array.from(new Set(cells.map((c) => Number(c[xKey])))).filter(Number.isFinite).sort((a, b) => a - b)
      const yVals = Array.from(new Set(cells.map((c) => Number(c[yKey])))).filter(Number.isFinite).sort((a, b) => a - b)
      const cellMap = new Map<string, Record<string, unknown>>()
      for (const c of cells) cellMap.set(`${Number(c[yKey])}|${Number(c[xKey])}`, c)
      return {
        kind: 'grid' as const,
        optionId: String(raw.option_id || output.recommended_option_id || ''),
        xKey,
        yKey,
        xLabel: String(raw.x_label || assumptionLabelByKey.get(xKey) || xKey),
        yLabel: String(raw.y_label || assumptionLabelByKey.get(yKey) || yKey),
        metricKey,
        metricFormat: metricSpec?.format ?? 'percent',
        xVals,
        yVals,
        cellMap,
      }
    }
    if (Array.isArray(raw.scenarios) && raw.scenarios.length > 0) {
      return {
        kind: 'scenarios' as const,
        scenarios: raw.scenarios as Array<{ label?: string; gross_margin_rate?: number; feasible?: boolean; net_profit_cny?: number }>,
      }
    }
    return null
  }, [output.sensitivity_matrix, output.recommended_option_id, assumptionLabelByKey, metricSpecs, metricByKey])
  const maxSwing = Math.max(0.0001, ...tornado.map((t) => Math.abs(Number(t.impact_span ?? t.swing ?? 0))))

  if (tornado.length === 0 && margins.length === 0 && !sensitivityGrid) return null

  const formatAxisVal = (key: string, v: number) => {
    if (key.includes('pct') || key.includes('rate')) {
      return v > 0 ? `+${(v * 100).toFixed(0)}%` : `${(v * 100).toFixed(0)}%`
    }
    if (key.includes('factor')) return `${v.toFixed(1)}×`
    return Number.isInteger(v) ? String(v) : v.toFixed(2)
  }

  return (
    <div className="space-y-3 rounded-lg border bg-panel p-3 text-xs" data-domain-visual-plugin="manufacturing.sensitivity_heatmap">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-fg">敏感性分析与稳健性评估</span>
        {output.simulation_summary && (
          <span className="tnum text-2xs text-faint">
            仿真评估 {output.simulation_summary.evaluations} 次 · 耗时 {output.simulation_summary.elapsed_ms} ms
          </span>
        )}
      </div>

      {tornado.length > 0 && (
        <div className="space-y-1.5">
          <div className="text-2xs font-medium text-dim">关键变量对目标指标的敏感性排序</div>
          {tornado.slice(0, 5).map((item, idx) => {
            const swing = Math.abs(Number(item.impact_span ?? item.swing ?? 0))
            const widthPct = swing <= 1e-9 ? 4 : Math.max(8, Math.min(100, (swing / maxSwing) * 100))
            const mSpec = item.metric ? (metricByKey.get(item.metric) ?? METRIC_LABEL_FALLBACKS[item.metric]) : undefined
            return (
              <div key={`${item.option_id ?? ''}-${item.variable}-${idx}`} className="space-y-0.5 text-2xs">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-fg">
                    {item.option_id && <span className="mono mr-1 text-dim">[{item.option_id}]</span>}
                    {item.label || item.variable}
                    {item.metric && <span className="ml-1 text-faint">（{mSpec?.label || item.metric}）</span>}
                  </span>
                  <span className="mono tnum text-dim">
                    波幅 {mSpec?.format === 'percent' ? `${(swing * 100).toFixed(2)}%` : formatDecisionMetric(swing, mSpec?.format)}
                  </span>
                </div>
                <div className="h-2 w-full overflow-hidden rounded-full bg-elev">
                  <div
                    className="h-full rounded-full"
                    style={{ width: `${widthPct}%`, background: idx === 0 ? 'var(--viz-2)' : 'var(--viz-1)' }}
                  />
                </div>
              </div>
            )
          })}
        </div>
      )}

      {sensitivityGrid && (
        <div className="space-y-1.5" data-decision-sensitivity-matrix="">
          <div className="text-2xs font-medium text-dim">
            双因素敏感性压力测试矩阵
            {sensitivityGrid.kind === 'grid' && sensitivityGrid.optionId
              ? `（方案 ${sensitivityGrid.optionId}：${sensitivityGrid.xLabel} × ${sensitivityGrid.yLabel}）`
              : ''}
          </div>
          {sensitivityGrid.kind === 'grid' ? (
            <div className="overflow-x-auto rounded border bg-bg">
              <table className="w-full min-w-[440px] border-separate border-spacing-0 text-center text-2xs">
                <thead className="bg-elev text-dim">
                  <tr>
                    <th className="border-b border-r px-2 py-1.5 text-left font-medium">
                      {sensitivityGrid.yLabel} \ {sensitivityGrid.xLabel}
                    </th>
                    {sensitivityGrid.xVals.map((xv) => (
                      <th key={xv} className="tnum border-b px-2 py-1.5 font-medium">
                        {formatAxisVal(sensitivityGrid.xKey, xv)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="tnum divide-y">
                  {sensitivityGrid.yVals.map((yv) => (
                    <tr key={yv}>
                      <td className="border-r bg-elev/60 px-2 py-1.5 text-left font-medium text-dim">
                        {formatAxisVal(sensitivityGrid.yKey, yv)}
                      </td>
                      {sensitivityGrid.xVals.map((xv) => {
                        const cell = sensitivityGrid.cellMap.get(`${yv}|${xv}`)
                        const ok = cell?.feasible !== false
                        const rawVal = cell?.[sensitivityGrid.metricKey] ?? cell?.gross_margin_rate
                        const val = typeof rawVal === 'number' ? rawVal : null
                        return (
                          <td
                            key={xv}
                            className="px-2 py-1.5 font-medium"
                            style={{
                              color: ok ? 'var(--st-done)' : 'var(--st-failed)',
                              background: ok ? 'var(--st-done-soft)' : 'var(--st-failed-soft)',
                            }}
                          >
                            {val != null ? formatDecisionMetric(val, sensitivityGrid.metricFormat) : '—'}
                            <span className="ml-1 text-faint">{ok ? '✓' : '✕'}</span>
                          </td>
                        )
                      })}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="grid gap-1.5 sm:grid-cols-2 lg:grid-cols-4">
              {sensitivityGrid.scenarios.slice(0, 8).map((sc, idx) => {
                const ok = sc.feasible !== false
                return (
                  <div
                    key={idx}
                    className="rounded border p-2 text-2xs"
                    style={{
                      borderColor: ok ? 'color-mix(in srgb, var(--st-done) 35%, var(--border))' : 'color-mix(in srgb, var(--st-failed) 40%, var(--border))',
                      background: ok ? 'var(--st-done-soft)' : 'var(--st-failed-soft)',
                    }}
                  >
                    <div className="truncate font-medium text-fg">{sc.label || `情景 ${idx + 1}`}</div>
                    <div className="tnum mt-1 flex items-center justify-between gap-1">
                      <span className="font-semibold" style={{ color: ok ? 'var(--st-done)' : 'var(--st-failed)' }}>
                        {sc.gross_margin_rate != null ? `毛利 ${(sc.gross_margin_rate * 100).toFixed(1)}%` : ok ? '可行' : '破线'}
                      </span>
                      <span className="text-faint">{ok ? '达标' : '突破红线'}</span>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}

      {margins.length > 0 && (
        <div className="space-y-1.5">
          <div className="text-2xs font-medium text-dim">临界安全边际（突破硬约束前的最大容忍波动）</div>
          <div className="grid gap-2 sm:grid-cols-2">
            {margins.slice(0, 4).map((m, idx) => (
              <div key={`${m.option_id}-${m.variable}-${idx}`} className="rounded border bg-bg p-2 text-2xs">
                <div className="flex items-center justify-between gap-1">
                  <span className="font-medium text-fg">
                    <span className="mono">{m.option_id}</span> · {m.label || m.variable}
                  </span>
                  {m.max_drift_pct != null && (
                    <span className="mono tnum font-semibold" style={{ color: 'var(--viz-3)' }}>
                      ±{Math.abs(m.max_drift_pct).toFixed(2)}%
                    </span>
                  )}
                </div>
                {m.summary && <div className="mt-0.5 text-dim">{m.summary}</div>}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

function ParetoFrontierChart({ output }: { output: HarnessDecisionOutput }) {
  const metrics = useMemo(() => resolveMetricSpecs(output), [output])
  const [hoveredId, setHoveredId] = useState<string | null>(null)
  const xMetric = metrics[0]
  const yMetric = metrics[1]
  if (!xMetric || !yMetric || output.options.length < 2) return null

  const pts = output.options
    .map((o) => ({
      option: o,
      x: o.projected_metrics?.[xMetric.key],
      y: o.projected_metrics?.[yMetric.key],
    }))
    .filter((p): p is { option: HarnessDecisionOption; x: number; y: number } => Number.isFinite(p.x) && Number.isFinite(p.y))
  if (pts.length < 2) return null

  const xs = pts.map((p) => p.x)
  const ys = pts.map((p) => p.y)
  const minX = Math.min(...xs)
  const maxX = Math.max(...xs)
  const minY = Math.min(...ys)
  const maxY = Math.max(...ys)
  const spanX = Math.max(1e-6, maxX - minX)
  const spanY = Math.max(1e-6, maxY - minY)

  const W = 460
  const H = 196
  const padL = 74
  const padR = 54
  const padT = 18
  const padB = 34
  const plotW = W - padL - padR
  const plotH = H - padT - padB
  const toX = (v: number) => (maxX === minX ? padL + plotW / 2 : padL + ((v - minX) / spanX) * plotW)
  const toY = (v: number) => (maxY === minY ? padT + plotH / 2 : padT + plotH - ((v - minY) / spanY) * plotH)

  const frontierPts = pts
    .filter((p) => p.option.feasible && p.option.pareto_rank === 1)
    .sort((a, b) => a.x - b.x)
  const polylinePoints = frontierPts.map((p) => `${toX(p.x).toFixed(1)},${toY(p.y).toFixed(1)}`).join(' ')
  const hovered = pts.find((p) => p.option.option_id === hoveredId) ?? null

  return (
    <div className="space-y-2 rounded-lg border bg-panel p-3 text-xs" data-decision-pareto-chart="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-fg">多目标均衡方案分布图（{xMetric.label} vs {yMetric.label}）</span>
        <div className="flex flex-wrap items-center gap-2 text-2xs text-faint">
          <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-[var(--accent)]" />推荐</span>
          <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-[var(--st-done)]" />均衡前沿</span>
          <span className="inline-flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-[var(--st-failed)]" />破红线</span>
        </div>
      </div>
      <div className="overflow-x-auto">
        <svg viewBox={`0 0 ${W} ${H}`} className="h-44 w-full max-w-[540px]" role="img" aria-label="多目标均衡方案分布图">
          <line x1={padL} y1={padT} x2={padL} y2={padT + plotH} stroke="var(--border-strong)" strokeWidth={1} />
          <line x1={padL} y1={padT + plotH} x2={padL + plotW} y2={padT + plotH} stroke="var(--border-strong)" strokeWidth={1} />
          {frontierPts.length >= 2 && (
            <polyline
              fill="none"
              stroke="var(--st-done)"
              strokeWidth={1.5}
              strokeDasharray="4 3"
              points={polylinePoints}
            />
          )}
          {pts.map((p) => {
            const cx = toX(p.x)
            const cy = toY(p.y)
            const isRec = p.option.option_id === output.recommended_option_id
            const isFront = p.option.feasible && p.option.pareto_rank === 1
            const flipLabel = cx > padL + plotW * 0.78
            const fill = !p.option.feasible
              ? 'var(--st-failed)'
              : isRec
                ? 'var(--accent)'
                : isFront
                  ? 'var(--st-done)'
                  : 'var(--text-faint)'
            return (
              <g
                key={p.option.option_id}
                tabIndex={0}
                role="button"
                aria-label={`${p.option.option_id}：${xMetric.label} ${formatDecisionMetric(p.x, xMetric.format)}，${yMetric.label} ${formatDecisionMetric(p.y, yMetric.format)}`}
                className="cursor-pointer outline-none"
                onMouseEnter={() => setHoveredId(p.option.option_id)}
                onMouseLeave={() => setHoveredId(null)}
                onFocus={() => setHoveredId(p.option.option_id)}
                onBlur={() => setHoveredId(null)}
                onClick={() => setHoveredId((prev) => (prev === p.option.option_id ? null : p.option.option_id))}
              >
                <circle cx={cx} cy={cy} r={isRec ? 6.5 : 5} fill={fill} stroke="var(--bg-panel)" strokeWidth={1.5} />
                <text
                  x={flipLabel ? cx - 9 : cx + 9}
                  y={cy + 3}
                  textAnchor={flipLabel ? 'end' : 'start'}
                  fontSize={10}
                  fill="var(--text-dim)"
                  className="mono"
                >
                  {p.option.option_id}
                </text>
              </g>
            )
          })}
          <text x={padL + plotW / 2} y={H - 6} textAnchor="middle" fontSize={10} fill="var(--text-faint)">
            {xMetric.label}（{formatDecisionMetric(minX, xMetric.format, xMetric.unit)} → {formatDecisionMetric(maxX, xMetric.format, xMetric.unit)}）
          </text>
          <text x={padL - 8} y={padT - 6} textAnchor="end" fontSize={9.5} fill="var(--text-dim)">
            {yMetric.label}
          </text>
          <text x={padL - 8} y={padT + 10} textAnchor="end" fontSize={10} fill="var(--text-faint)">
            {formatDecisionMetric(maxY, yMetric.format, yMetric.unit)}
          </text>
          <text x={padL - 8} y={padT + plotH} textAnchor="end" fontSize={10} fill="var(--text-faint)">
            {formatDecisionMetric(minY, yMetric.format, yMetric.unit)}
          </text>
        </svg>
      </div>
      {hovered && (
        <div className="rounded border bg-bg px-2.5 py-1.5 text-2xs text-dim">
          <span className="mono font-semibold text-fg">{hovered.option.option_id}</span>：{hovered.option.summary} ·{' '}
          {xMetric.label} {formatDecisionMetric(hovered.x, xMetric.format)} · {yMetric.label} {formatDecisionMetric(hovered.y, yMetric.format)}
        </div>
      )}
    </div>
  )
}

function UncertaintyIntervalChart({ output }: { output: HarnessDecisionOutput }) {
  const pctMap = output.simulation_summary?.percentiles_by_option
  const metrics = useMemo(() => resolveMetricSpecs(output), [output])
  const primary = metrics[0]
  if (!pctMap || !primary) return null

  const rows = Object.entries(pctMap)
    .map(([optId, mMap]) => {
      const m = mMap?.[primary.key]
      if (!m || m.p10 == null || m.p50 == null || m.p90 == null) return null
      return { optId, p10: Number(m.p10), p50: Number(m.p50), p90: Number(m.p90) }
    })
    .filter((r): r is { optId: string; p10: number; p50: number; p90: number } => r !== null)
  if (rows.length === 0) return null

  const minVal = Math.min(...rows.map((r) => r.p10))
  const maxVal = Math.max(...rows.map((r) => r.p90))
  const span = Math.max(1e-6, maxVal - minVal)
  const pos = (v: number) => Math.max(0, Math.min(100, ((v - minVal) / span) * 100))

  return (
    <div className="space-y-2 rounded-lg border bg-panel p-3 text-xs" data-decision-uncertainty-chart="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-fg">不确定性区间分布（{primary.label} · P10 / P50 / P90）</span>
        <span className="text-2xs text-faint">蒙特卡洛压力抽样分位数</span>
      </div>
      <div className="space-y-2">
        {rows.map((r) => {
          const leftPct = pos(r.p10)
          const rightPct = pos(r.p90)
          const widthPct = Math.max(4, Math.min(100, rightPct - leftPct))
          const clampedLeft = Math.max(0, Math.min(leftPct, 100 - widthPct))
          const midPct = Math.max(1, Math.min(99, pos(r.p50)))
          const isRec = r.optId === output.recommended_option_id
          return (
            <div key={r.optId} className="space-y-1 text-2xs">
              <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5">
                <span className="mono font-medium text-fg">
                  {r.optId}{isRec ? '（推荐）' : ''}
                </span>
                <span className="tnum text-dim">
                  P10 {formatDecisionMetric(r.p10, primary.format)} · 中位 {formatDecisionMetric(r.p50, primary.format)} · P90 {formatDecisionMetric(r.p90, primary.format)}
                </span>
              </div>
              <div className="relative h-2.5 w-full overflow-hidden rounded-full bg-elev">
                <div
                  className="absolute top-0.5 h-1.5 rounded-full"
                  style={{
                    left: `${clampedLeft}%`,
                    width: `${widthPct}%`,
                    background: isRec ? 'var(--accent)' : 'var(--viz-1)',
                    opacity: 0.45,
                  }}
                />
                <div
                  className="absolute top-0 h-2.5 w-1 -translate-x-0.5 rounded-full"
                  style={{
                    left: `${midPct}%`,
                    background: isRec ? 'var(--accent)' : 'var(--text)',
                  }}
                />
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

export function SimulationDistributionChart({ output }: { output: HarnessDecisionOutput }) {
  const sim = output.simulation_summary
  const histograms = sim?.histograms_by_option ?? {}
  const winProbs = sim?.win_probability_by_option ?? {}
  const tailRisks = sim?.tail_risk_by_option ?? {}
  const optIds = Object.keys(histograms)
  const [selectedOptId, setSelectedOptId] = useState<string>(
    () => (output.recommended_option_id && histograms[output.recommended_option_id] ? output.recommended_option_id : optIds[0] ?? ''),
  )

  useEffect(() => {
    if (output.recommended_option_id && histograms[output.recommended_option_id]) {
      setSelectedOptId(output.recommended_option_id)
    } else if (optIds.length > 0 && !histograms[selectedOptId]) {
      setSelectedOptId(optIds[0])
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [output.decision_id, output.recommended_option_id])

  const metrics = useMemo(() => resolveMetricSpecs(output), [output])
  const hasWinProbs = Object.keys(winProbs).length > 0
  if (!sim || (optIds.length === 0 && !hasWinProbs)) return null

  const activeOptId = histograms[selectedOptId] ? selectedOptId : optIds[0]
  const hist = activeOptId ? histograms[activeOptId] : undefined
  const metricSpec = metrics.find((m) => m.key === hist?.metric) ?? metrics[0]
  const tail = activeOptId && hist ? tailRisks[activeOptId]?.[hist.metric] : undefined

  const maxCount = hist ? Math.max(1, ...hist.counts) : 1
  const edgeMin = hist && hist.edges.length > 0 ? hist.edges[0] : 0
  const edgeMax = hist && hist.edges.length > 1 ? hist.edges[hist.edges.length - 1] : 1
  const edgeSpan = Math.max(1e-9, edgeMax - edgeMin)
  const xPct = (v: number) => Math.max(0, Math.min(100, ((v - edgeMin) / edgeSpan) * 100))

  return (
    <div className="space-y-3 rounded-lg border bg-panel p-3.5 text-xs" data-decision-distribution-chart="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-semibold text-fg">大规模情景分布与尾部风险</span>
          {sim.mc_trials && sim.mc_trials > 0 ? (
            <span className="mono rounded bg-accent-soft px-1.5 py-0.5 text-2xs font-medium text-[var(--accent)]">
              {sim.mc_trials.toLocaleString('zh-CN')} 次{sim.vectorized ? '向量化仿真' : '蒙特卡洛'} · {sim.elapsed_ms}ms
            </span>
          ) : null}
        </div>
        {optIds.length > 1 && (
          <div className="inline-flex flex-wrap gap-1 text-2xs" role="group" aria-label="切换查看方案分布">
            {optIds.map((oid) => (
              <button
                key={oid}
                type="button"
                className={clsx(
                  'mono rounded border px-2 py-0.5 transition-colors',
                  activeOptId === oid
                    ? 'border-[var(--accent)] bg-accent-soft font-medium text-[var(--accent)]'
                    : 'bg-bg text-dim hover:text-fg',
                )}
                onClick={() => setSelectedOptId(oid)}
              >
                {oid}{oid === output.recommended_option_id ? ' ★' : ''}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* 各方案最优胜出概率对比条 */}
      {hasWinProbs && (
        <div className="space-y-1.5 rounded border bg-bg p-2.5 text-2xs">
          <div className="font-medium text-dim">全情景横向胜出概率（满足全部硬约束且主目标最优的占比）</div>
          <div className="grid gap-1.5 sm:grid-cols-2">
            {output.options
              .filter((o) => typeof winProbs[o.option_id] === 'number')
              .map((o) => {
                const wp = winProbs[o.option_id] ?? 0
                const isRec = o.option_id === output.recommended_option_id
                return (
                  <div key={o.option_id} className="space-y-0.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="mono truncate font-medium text-fg">
                        {o.option_id}{isRec ? '（推荐）' : o.is_baseline ? '（基线）' : ''}
                      </span>
                      <span className="tnum font-semibold text-fg">{(wp * 100).toFixed(1)}%</span>
                    </div>
                    <div className="h-1.5 w-full overflow-hidden rounded-full bg-elev">
                      <div
                        className="h-full rounded-full"
                        style={{
                          width: `${Math.max(1, Math.min(100, wp * 100))}%`,
                          background: isRec ? 'var(--accent)' : o.is_baseline ? 'var(--text-faint)' : 'var(--viz-1)',
                        }}
                      />
                    </div>
                  </div>
                )
              })}
          </div>
        </div>
      )}

      {/* 20-bin 概率分布直方图 + P05 / P50 / P95 标线 */}
      {hist && hist.counts.length > 0 && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2 text-2xs text-dim">
            <span>
              方案 <span className="mono font-medium text-fg">{activeOptId}</span> · 指标「{metricSpec?.label || hist.metric}」概率密度分布
            </span>
            <span className="tnum">
              P05 {formatDecisionMetric(hist.p05, metricSpec?.format, metricSpec?.unit)} · 中位 {formatDecisionMetric(hist.p50, metricSpec?.format, metricSpec?.unit)} · P95 {formatDecisionMetric(hist.p95, metricSpec?.format, metricSpec?.unit)}
            </span>
          </div>
          <div className="relative rounded border bg-bg px-2.5 pb-2 pt-3">
            <svg viewBox="0 0 400 112" className="h-28 w-full overflow-visible" role="img" aria-label="蒙特卡洛概率分布直方图">
              {hist.counts.map((cnt, idx) => {
                const bw = 400 / hist.counts.length
                const bh = Math.max(1, (cnt / maxCount) * 86)
                const binCenter = hist.edges[idx] != null && hist.edges[idx + 1] != null
                  ? (hist.edges[idx] + hist.edges[idx + 1]) / 2
                  : hist.p50
                const isMinimize = metricSpec?.direction === 'minimize'
                const inTail = isMinimize ? binCenter >= hist.p95 : binCenter <= hist.p05
                return (
                  <rect
                    key={idx}
                    x={idx * bw + 1}
                    y={96 - bh}
                    width={Math.max(2, bw - 2)}
                    height={bh}
                    rx={1.5}
                    fill={inTail ? 'var(--err)' : activeOptId === output.recommended_option_id ? 'var(--accent)' : 'var(--viz-1)'}
                    fillOpacity={inTail ? 0.55 : 0.72}
                  >
                    <title>
                      {`${formatDecisionMetric(hist.edges[idx], metricSpec?.format, metricSpec?.unit)} ～ ${formatDecisionMetric(hist.edges[idx + 1], metricSpec?.format, metricSpec?.unit)}：${cnt.toLocaleString('zh-CN')} 次（${((cnt / Math.max(1, hist.total)) * 100).toFixed(1)}%）`}
                    </title>
                  </rect>
                )
              })}
              {/* P05、P50、P95 竖向参考线与直接文字标注 */}
              <line x1={xPct(hist.p05) * 4} y1={12} x2={xPct(hist.p05) * 4} y2={98} stroke="var(--err)" strokeWidth={1.2} strokeDasharray="3 2" />
              <text x={Math.max(14, Math.min(386, xPct(hist.p05) * 4))} y={9} textAnchor="middle" fontSize="8.5" fill="var(--err)">P05</text>
              <line x1={xPct(hist.p50) * 4} y1={12} x2={xPct(hist.p50) * 4} y2={98} stroke="var(--text)" strokeWidth={1.5} />
              <text x={Math.max(18, Math.min(382, xPct(hist.p50) * 4))} y={9} textAnchor="middle" fontSize="8.5" fill="var(--text)">中位</text>
              <line x1={xPct(hist.p95) * 4} y1={12} x2={xPct(hist.p95) * 4} y2={98} stroke="var(--ok)" strokeWidth={1.2} strokeDasharray="3 2" />
              <text x={Math.max(14, Math.min(386, xPct(hist.p95) * 4))} y={9} textAnchor="middle" fontSize="8.5" fill="var(--ok)">P95</text>
              <text x={4} y={109} fontSize="9" fill="var(--text-faint)">
                {formatDecisionMetric(edgeMin, metricSpec?.format, metricSpec?.unit)}
              </text>
              <text x={396} y={109} fontSize="9" fill="var(--text-faint)" textAnchor="end">
                {formatDecisionMetric(edgeMax, metricSpec?.format, metricSpec?.unit)}
              </text>
            </svg>
          </div>
          {tail && (
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div className="rounded border bg-bg px-2 py-1.5 text-2xs">
                <div className="text-faint">期望均值</div>
                <div className="tnum font-semibold text-fg">{formatDecisionMetric(tail.mean, metricSpec?.format, metricSpec?.unit)}</div>
              </div>
              <div className="rounded border bg-bg px-2 py-1.5 text-2xs">
                <div className="text-faint">波动幅度（标准差）</div>
                <div className="tnum font-semibold text-fg">{formatDecisionMetric(tail.std, metricSpec?.format, metricSpec?.unit)}</div>
              </div>
              <div className="rounded border bg-bg px-2 py-1.5 text-2xs" title="VaR 95%：在 95% 情景下结果不差于该底线">
                <div className="text-faint">较差情景底线（95% 置信）</div>
                <div className="tnum font-semibold text-[var(--warn)]">{formatDecisionMetric(tail.var95, metricSpec?.format, metricSpec?.unit)}</div>
              </div>
              <div className="rounded border bg-bg px-2 py-1.5 text-2xs" title="CVaR 95%：极端最差 5% 情景的平均表现">
                <div className="text-faint">极端最差 5% 均值</div>
                <div className="tnum font-semibold text-[var(--err)]">{formatDecisionMetric(tail.cvar95, metricSpec?.format, metricSpec?.unit)}</div>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

const DOMAIN_VISUAL_PLUGINS: Record<string, ComponentType<{ output: HarnessDecisionOutput }>> = {
  'manufacturing.sensitivity_heatmap': ManufacturingSensitivityPlugin,
}

/** 开放给垂直行业扩展的声明式可视化插件注册入口 */
export function registerDomainVisualPlugin(
  name: string,
  component: ComponentType<{ output: HarnessDecisionOutput }>,
): void {
  if (name.trim()) {
    DOMAIN_VISUAL_PLUGINS[name.trim()] = component
  }
}

export function DomainVisualSlot({ output }: { output: HarnessDecisionOutput }) {
  const pluginKey = output.ui_schema?.visual_plugin
  const CustomPlugin = pluginKey ? DOMAIN_VISUAL_PLUGINS[pluginKey] : undefined
  const margins = output.simulation_summary?.safety_margins ?? []

  return (
    <div className="space-y-3" data-domain-visual-slot="">
      <SimulationDistributionChart output={output} />
      <details className="rounded-lg border bg-panel px-3 py-2 text-xs">
        <summary className="cursor-pointer font-medium text-dim select-none">
          展开多目标均衡与分位区间对比图（高级分析）
        </summary>
        <div className="mt-3 grid gap-3 xl:grid-cols-2">
          <ParetoFrontierChart output={output} />
          <UncertaintyIntervalChart output={output} />
        </div>
      </details>
      {CustomPlugin ? (
        <CustomPlugin output={output} />
      ) : margins.length > 0 ? (
        <div className="space-y-2 rounded-lg border bg-panel p-3 text-xs" data-domain-visual-plugin="fallback">
          <div className="font-medium text-fg">稳健性与临界安全边际</div>
          <div className="grid gap-2 sm:grid-cols-2">
            {margins.slice(0, 4).map((m, idx) => (
              <div key={idx} className="rounded border bg-bg p-2 text-2xs">
                <div className="font-medium text-fg">
                  <span className="mono">{m.option_id}</span> · {m.label || m.variable}
                </div>
                <div className="mt-0.5 text-dim">{m.summary || `临界值 ${String(m.breach_threshold ?? '—')}`}</div>
              </div>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  )
}
