import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  FileText,
  Network,
  Scale,
  Search,
} from 'lucide-react'
import type {
  TurnAttributionTreeItem,
  TurnPendingTopology,
} from '../api/chatTurns'
import { Spinner } from '../components/ui'
import { Markdown } from './Markdown'

export const VERDICT_LABELS: Record<string, string> = {
  normal_fluctuation: '波动处于历史稳健正常区间',
  partial_target_halted: '目标期未完结（已早停避免误判）',
  insufficient_history: '历史基线期次不足',
  attributed: '已完成多跳归因与对照组富集核验',
  anomalous_drill: '偏离历史稳健基线，进入下钻归因',
  localized_without_events: '已定位偏离对象队列（未检出独占异常事件）',
  no_anomalous_entities: '未检出显著偏离个体对象',
  within_band: '处于历史常规波动范围内',
  outside_band: '超出历史常规波动范围',
  far_outside_band: '明显超出历史常规波动范围',
}

export function formatVerdictLabel(raw: unknown): string {
  const s = String(raw ?? '').trim()
  return VERDICT_LABELS[s] ?? (s || '已核查')
}

function formatWithUnit(val: unknown, unit?: string): string {
  if (val === null || val === undefined || val === '') return ''
  const u = (unit ?? '').trim()
  return u ? `${String(val)}${u === '%' ? '%' : ` ${u}`}` : String(val)
}

function formatPeriod(period: unknown, weekday: unknown): string {
  const p = String(period ?? '').trim()
  const wd = String(weekday ?? '').trim()
  return wd ? `${p}（${wd}）` : p
}

export function AttributionFunnelCard({
  tree,
  confirmedScope,
  pendingTopology,
  readOnly = false,
  canOpenDecision = true,
  previewBusy = false,
  forceDrillBusy = false,
  highlighted = false,
  defaultExpanded = true,
  turnId,
  onPreviewProposed,
  onForceDrill,
}: {
  tree: TurnAttributionTreeItem
  confirmedScope?: string
  pendingTopology?: TurnPendingTopology | null
  readOnly?: boolean
  canOpenDecision?: boolean
  previewBusy?: boolean
  forceDrillBusy?: boolean
  highlighted?: boolean
  defaultExpanded?: boolean
  turnId?: string | null
  onPreviewProposed?: () => void
  onForceDrill?: () => void
}) {
  const [reportOpen, setReportOpen] = useState(defaultExpanded)
  useEffect(() => {
    if (highlighted) setReportOpen(true)
  }, [highlighted])

  if (tree.evidence_status === 'observation_only') {
    return <section className="w-full min-w-0 space-y-2 break-words rounded-md border bg-elev p-3 text-xs"
      data-attribution-funnel-card={tree.alias} data-attribution-highlighted={highlighted ? 'true' : undefined}
      data-observation-only="">
      <h3 className="flex flex-wrap items-center gap-2 font-semibold">
        两期对比 · {tree.metric_name}
        {confirmedScope && <span className="font-normal text-dim">{confirmedScope}</span>}
        <span className="rounded bg-soft px-1.5 py-0.5 text-dim">仅供观察</span>
      </h3>
      {tree.summary_markdown ? <Markdown text={tree.summary_markdown} dense /> :
        <p>对比 {tree.base_period} 与 {tree.target_period}，目前缺少独立核验。</p>}
      <p>现有依据不足以确认这次变化是否异常，也无法确认原因。</p>
      {tree.attribution_run_id && <Link className="btn btn-xs" data-attribution-open-run=""
        to={'/monitoring/checks/' + encodeURIComponent(tree.attribution_run_id)}>查看检查依据</Link>}
    </section>
  }

  const l0 = (tree.stages?.l0_gate ?? {}) as Record<string, unknown>
  const l1 = (tree.stages?.l1_factors ?? {}) as Record<string, unknown>
  const l2 = (tree.stages?.l2_entities ?? {}) as Record<string, unknown>
  const l3 = (tree.stages?.l3_topology_events ?? {}) as Record<string, unknown>
  const factors = Array.isArray(l1.factors) ? (l1.factors as Record<string, unknown>[]) : []
  const earlySnapshot = Array.isArray(l1.snapshot) ? (l1.snapshot as Record<string, unknown>[]) : []
  const anomCohort = Array.isArray(l2.anomalous_cohort) ? (l2.anomalous_cohort as string[]) : []
  const hops = Array.isArray(l3.hops_traversed) ? (l3.hops_traversed as Record<string, unknown>[]) : []
  const enriched = Array.isArray(l3.enriched_events) ? (l3.enriched_events as Record<string, unknown>[]) : []
  const pruned = Array.isArray(l3.pruned_background_events) ? (l3.pruned_background_events as Record<string, unknown>[]) : []
  const dqWarnings = Array.isArray(tree.data_quality_warnings) ? tree.data_quality_warnings : []

  const unit = String(tree.unit ?? l0.unit ?? '').trim()
  const scopeLabel = String(tree.scope_label ?? l0.scope_label ?? '').trim()
  const compWarn = String(l0.comparability_warning ?? '').trim()
  const seasonality = (l0.seasonality && typeof l0.seasonality === 'object'
    ? l0.seasonality
    : null) as Record<string, unknown> | null
  const isNormalEarlyStop = tree.verdict === 'normal_fluctuation'
  const isForceDrilled = Boolean(l0.force_drilled)
  const cmpMode = String(l0.comparison_mode ?? '')

  const pendingTotal = pendingTopology?.total ?? 0
  const pendingEnts = pendingTopology?.entity_candidates ?? 0
  const pendingLinks = pendingTopology?.metric_links ?? 0
  const decisionQuestion = isNormalEarlyStop
    ? `基于「${tree.metric_name || tree.metric_key}」当前基线水平（${scopeLabel || '当前口径'}，未检出统计异常）评估常规优化方案`
    : `针对指标「${tree.metric_name || tree.metric_key}」（${scopeLabel || '当前口径'}）异动（${formatVerdictLabel(l0.verdict_code ?? tree.verdict)}）制定应对决策`
  const decisionUrl = `/decisions/new?${turnId ? `turn=${encodeURIComponent(turnId)}&` : ''}q=${encodeURIComponent(decisionQuestion)}`

  return (
    <div
      className={`w-full basis-full space-y-2.5 rounded-md border bg-elev p-3 text-xs transition-all ${
        highlighted ? 'border-[var(--accent)] ring-2 ring-[var(--accent)]/25' : ''
      }`}
      data-attribution-funnel-card={tree.alias}
      data-attribution-highlighted={highlighted ? 'true' : undefined}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5 font-semibold text-fg">
          <Network size={14} className="text-[var(--accent)]" aria-hidden />
          <span>变化原因分析（{tree.metric_name || tree.metric_key}）</span>
          {highlighted && (
            <span className="rounded-full bg-accent-soft/30 px-1.5 py-0.5 text-2xs font-medium text-[var(--accent)]">
              刚刚完成
            </span>
          )}
          {scopeLabel && (
            <span className="rounded border bg-panel px-1.5 py-0.5 text-2xs font-normal text-dim">
              范围：{scopeLabel}
            </span>
          )}
          {cmpMode === 'wow_same_weekday' && (
            <span className="rounded border bg-panel px-1.5 py-0.5 text-2xs font-normal text-dim">
              同星期对比
            </span>
          )}
          {isForceDrilled && (
            <span className="rounded border border-[var(--warn)]/40 px-1.5 py-0.5 text-2xs font-normal text-[var(--warn)]">
              强制下钻
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5 text-2xs">
          {tree.used_unconfirmed_topology && (
            <span className="rounded border border-[var(--warn)]/40 px-1.5 py-0.5 text-[var(--warn)]">
              含未确认候选拓扑（临时试探）
            </span>
          )}
          {!readOnly && isNormalEarlyStop && onForceDrill && (
            <button
              type="button"
              className="inline-flex items-center gap-1 rounded border border-[var(--warn)]/50 bg-panel px-1.5 py-0.5 font-medium text-[var(--warn)] hover:bg-hover disabled:opacity-50"
              disabled={forceDrillBusy}
              onClick={onForceDrill}
              title="忽略稳健基线早停门禁，强制展开 L1–L3 因子与对象下钻"
              data-attribution-force-drill=""
            >
              {forceDrillBusy ? <Spinner size={10} /> : <Search size={10} aria-hidden />} 忽略门禁强制下钻
            </button>
          )}
          {tree.attribution_run_id && (
            <Link
              to={canOpenDecision ? '/runs/' + tree.attribution_run_id : '/monitoring/checks/' + tree.attribution_run_id}
              className="inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 font-medium text-fg hover:bg-hover"
              title={canOpenDecision ? '前往记录页核验证据清单并导出报告' : '查看本次检查的依据和适用范围'}
              data-attribution-open-run=""
            >
              {canOpenDecision ? '打开可验证报告与导出' : '查看检查依据'} <ExternalLink size={10} aria-hidden />
            </Link>
          )}
          {canOpenDecision && (
            <Link
              to={decisionUrl}
              className={
                isNormalEarlyStop
                  ? 'inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 text-dim hover:bg-hover hover:text-fg'
                  : 'inline-flex items-center gap-1 rounded border border-[var(--accent)]/40 bg-accent-soft/20 px-1.5 py-0.5 font-medium text-[var(--accent)] hover:bg-accent-soft/40'
              }
              title={
                isNormalEarlyStop
                  ? '当前未检出统计异常，如需常规优化推演可谨慎进入决策工作台'
                  : '带着本轮异动归因数据与背景进入企业决策工作台，对比可行行动方案'
              }
              data-attribution-to-decision=""
            >
              <Scale size={10} aria-hidden /> {isNormalEarlyStop ? '基线常规优化推演' : '进入企业决策推演'}
            </Link>
          )}
        </div>
      </div>

      {/* 内嵌完整归因报告正文（无需跳去「记录」页也能原地阅读全部结论） */}
      {tree.summary_markdown && (
        <div className="rounded border bg-panel/80 text-xs" data-attribution-inline-report="">
          <button
            type="button"
            className="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left text-2xs font-medium text-fg hover:bg-hover/60"
            onClick={() => setReportOpen((v) => !v)}
            aria-expanded={reportOpen}
          >
            <span className="inline-flex items-center gap-1.5">
              <FileText size={11} className="text-[var(--accent)]" aria-hidden />
              归因报告正文（已绑定可验证证据）
            </span>
            {reportOpen ? <ChevronUp size={11} aria-hidden /> : <ChevronDown size={11} aria-hidden />}
          </button>
          {reportOpen && (
            <div className="border-t px-3 py-2 text-dim">
              <Markdown text={tree.summary_markdown} dense />
            </div>
          )}
        </div>
      )}

      {/* 口径/数据完整度与质量告警 */}
      {(compWarn || dqWarnings.length > 0) && (
        <div
          className="space-y-1 rounded border border-[var(--warn)]/40 bg-panel px-2.5 py-2 text-2xs text-dim"
          data-attribution-quality-warnings=""
        >
          <div className="flex items-center gap-1 font-semibold text-[var(--warn)]">
            <AlertTriangle size={11} aria-hidden />
            <span>口径与数据质量提醒</span>
          </div>
          {compWarn && <div>· 数据完整度：{compWarn}</div>}
          {dqWarnings.map((w, idx) => (
            <div key={`${w.code}-${idx}`}>· {w.message}</div>
          ))}
        </div>
      )}

      <div className="grid gap-2 sm:grid-cols-2">
        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">1. 稳健基线门禁</div>
          <div className="mt-1 space-y-0.5 text-dim">
            <div>
              基期 {formatPeriod(l0.base_period, l0.base_weekday)}（{formatWithUnit(l0.base_value, unit)}）
              → 目标期 {formatPeriod(l0.target_period, l0.target_weekday)}（{formatWithUnit(l0.target_value, unit)}）
            </div>
            <div>判定：{formatVerdictLabel(l0.verdict_code ?? tree.verdict)}</div>
            {seasonality && typeof seasonality.same_weekday_median === 'number' && (
              <div className="text-faint">
                历史 {String(seasonality.same_weekday_n ?? '')} 个{String(seasonality.target_weekday ?? '同星期')}中位数{' '}
                {formatWithUnit(seasonality.same_weekday_median, unit)}（合理带{' '}
                {formatWithUnit(seasonality.same_weekday_band_lo, unit)} – {formatWithUnit(seasonality.same_weekday_band_hi, unit)}，
                排第 {String(seasonality.same_weekday_rank_asc ?? '')}/{String(seasonality.same_weekday_total_n ?? '')}）
              </div>
            )}
            {Boolean(seasonality?.prev_day_period && seasonality.prev_day_period !== l0.base_period) && (
              <div className="text-faint">
                前一日 {formatPeriod(seasonality?.prev_day_period, seasonality?.prev_day_weekday)}：
                {formatWithUnit(seasonality?.prev_day_value, unit)}
                {typeof seasonality?.dod_pct_change === 'number'
                  ? `（日环比 ${(Number(seasonality.dod_pct_change) * 100).toFixed(1)}%）`
                  : ''}
              </div>
            )}
          </div>
        </div>

        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">2. 构成因子拆解</div>
          <div className="mt-1 text-dim">
            {Boolean(l1.performed) && factors.length > 0
              ? factors
                .map((f) => `${String(f.metric_name || f.metric_key)}（${Math.round(Number(f.share ?? 0) * 100)}%${f.pruned ? '，已剪除' : ''}）`)
                .join(' · ')
              : earlySnapshot.length > 0
                ? `早停附带因子快照：${earlySnapshot
                  .map((s) => `${String(s.metric_name || s.metric_key)} ${formatWithUnit(s.base_value, String(s.unit ?? ''))}→${formatWithUnit(s.target_value, String(s.unit ?? ''))}`)
                  .join(' · ')}`
                : `锁定叶指标 ${String(l1.focal_metric_name || tree.metric_name)}`}
          </div>
        </div>

        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">3. 偏离对象队列定位</div>
          <div className="mt-1 text-dim">
            {Boolean(l2.performed)
              ? `偏离组 ${anomCohort.length} 个（${anomCohort.slice(0, 5).join('、')}） · 正常对照组 ${String(l2.control_count ?? 0)} 个`
              : l2.skipped_reason
                ? String(l2.skipped_reason)
                : (isNormalEarlyStop || tree.verdict === 'partial_target_halted')
                  ? '已在门禁阶段早停'
                  : '该指标暂未绑定可拆分的已确认业务实体维度'}
          </div>
        </div>

        <div className="rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-fg">4. 跨源拓扑穿透与事件富集</div>
          <div className="mt-1 text-dim">
            穿透 {hops.length} 跳 · 富集异常事件 {enriched.length} 类 · 已排除背景噪声 {pruned.length} 类
          </div>
        </div>
      </div>

      {enriched.length > 0 && (
        <div className="space-y-1 rounded border bg-panel p-2 text-2xs">
          <div className="font-semibold text-[var(--ok)]">通过正常对照组检验的显著富集事件</div>
          {enriched.map((ev, idx) => {
            const liftVal = typeof ev.lift === 'number' && Number.isFinite(ev.lift) ? ev.lift : null
            const ctrlSize = Number(ev.ctrl_cohort_size ?? 0)
            const ctrlHits = Number(ev.ctrl_hit_entities ?? 0)
            const liftDesc =
              liftVal != null && !(ctrlSize === 0 || (ctrlHits === 0 && liftVal >= 99))
                ? `富集 ${liftVal} 倍`
                : String(
                    ev.lift_note ||
                      (ctrlSize === 0
                        ? '无有效对照组，仅展示命中频次'
                        : '对照组零命中，不展示虚高倍数'),
                  )
            return (
              <div key={idx} className="text-dim">
                · 【第 {String(ev.hop ?? 0)} 跳 · {String(ev.datasource)}.{String(ev.table_name)}】
                <strong className="ml-1 text-fg">{String(ev.event_type)}</strong>
                （偏离组 {String(ev.anom_hit_entities)}/{String(ev.anom_cohort_size)}，对照组 {String(ev.ctrl_hit_entities)}/{String(ev.ctrl_cohort_size)}，{liftDesc}）
              </div>
            )
          })}
        </div>
      )}

      {pruned.length > 0 && (
        <details className="rounded border bg-panel text-2xs">
          <summary className="cursor-pointer px-2 py-1.5 font-medium text-dim">
            查看已被正常对照组排除的全局背景噪声事件（{pruned.length} 类）
          </summary>
          <div className="space-y-1 border-t px-2 py-1.5 text-faint">
            {pruned.map((pev, idx) => (
              <div key={idx}>
                · <span className="mono text-dim">{String(pev.event_type)}</span>：{String(pev.reason ?? '')}
              </div>
            ))}
          </div>
        </details>
      )}

      {!readOnly && pendingTotal > 0 && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded border border-[var(--warn)]/40 bg-panel px-2.5 py-2 text-2xs"
          data-attribution-pending-topology=""
        >
          <div className="text-dim">
            检测到 {pendingTotal} 项候选拓扑尚未人工确认（默认正式归因仅穿透已确认关系）：
            {pendingEnts > 0 && (
              <Link to="/data/ontology" className="ml-1.5 font-medium text-[var(--accent)] hover:underline">
                去「数据 · 业务本体」审阅（{pendingEnts} 项）
              </Link>
            )}
            {pendingLinks > 0 && (
              <Link to="/ledger/calibers" className="ml-1.5 font-medium text-[var(--accent)] hover:underline">
                去「口径」审阅因子关系（{pendingLinks} 条）
              </Link>
            )}
          </div>
          {!tree.used_unconfirmed_topology && onPreviewProposed && (
            <button
              type="button"
              className="btn btn-xs"
              disabled={previewBusy}
              onClick={onPreviewProposed}
              title="不修改全局本体状态，仅在本轮带未确认候选标记临时预览候选拓扑穿透线索"
              data-attribution-preview-proposed=""
            >
              {previewBusy ? <Spinner size={11} /> : <Search size={11} aria-hidden />} 仅本轮带未确认标记临时试探
            </button>
          )}
        </div>
      )}
    </div>
  )
}
