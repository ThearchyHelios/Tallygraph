/**
 * 阶段 1 可决策性定界闸门卡（Gate 1 Decision Framing Card）。
 *
 * 当用户从纯查数/看总结的问数轮次进入，或仅选中了系统审计/观测计数指标时，
 * 拦截“硬猜一个营销预算方案”的反模式，引导用户用一句话明确要对比的业务行动，
 * 或直接一键套用企业受管决策蓝图。
 */
import { useEffect, useState } from 'react'
import { AlertTriangle, Compass, Database, Layers, Sparkles, X } from 'lucide-react'
import type {
  HarnessDecisionBlueprint,
  HarnessDecisionFraming,
  HarnessDecisionTurnContext,
} from '../api/harness'
import { Spinner } from '../components/ui'

export interface DecisionFramingCardProps {
  framing: HarnessDecisionFraming
  turnContext?: HarnessDecisionTurnContext | null
  blueprints?: HarnessDecisionBlueprint[]
  suggestedBlueprints?: Array<{
    blueprint_id: string
    key?: string
    name: string
    industry?: string
    description?: string
  }>
  busy?: boolean
  onSubmitFramedProblem: (problem: string, blueprintId?: string) => void
  onSelectBlueprint: (blueprintId: string) => void
  onForceDraft?: () => void
  onClose?: () => void
}

export function DecisionFramingCard({
  framing,
  turnContext = null,
  blueprints = [],
  suggestedBlueprints = [],
  busy = false,
  onSubmitFramedProblem,
  onSelectBlueprint,
  onForceDraft,
  onClose,
}: DecisionFramingCardProps) {
  const [customProblem, setCustomProblem] = useState('')

  useEffect(() => {
    setCustomProblem('')
  }, [framing.reason, turnContext?.turn_id])

  const bpList = blueprints.length > 0
    ? blueprints.slice(0, 4)
    : suggestedBlueprints.slice(0, 4)

  const findBlueprintIdByKey = (bpKey?: string): string | undefined => {
    if (!bpKey) return undefined
    const hit = blueprints.find((b) => b.key === bpKey || b.blueprint_id === bpKey)
      ?? suggestedBlueprints.find((b) => b.key === bpKey || b.blueprint_id === bpKey)
    return hit?.blueprint_id
  }

  return (
    <div
      className="space-y-4 rounded-lg border p-5 text-xs shadow-sm"
      style={{
        borderColor: 'color-mix(in srgb, var(--st-waiting) 50%, var(--border))',
        background: 'var(--bg-panel)',
      }}
      data-decision-framing-card=""
    >
      {/* 顶栏 */}
      <div className="flex flex-wrap items-start justify-between gap-2 border-b pb-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span
              className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-2xs font-semibold"
              style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
            >
              <Compass size={11} aria-hidden />
              阶段 1 决策定界闸门
            </span>
            {framing.judged_by === 'llm' && (
              <span
                className="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-2xs font-medium text-dim"
                title={framing.judge_model ? `由模型 ${framing.judge_model} 语义判定` : '由语言模型语义判定'}
              >
                <Sparkles size={10} aria-hidden />
                模型语义判定
              </span>
            )}
            <h2 className="text-sm font-semibold text-fg">
              请先明确本次要权衡的具体业务行动，再生成决策模型
            </h2>
          </div>
          <p className="leading-relaxed text-dim">{framing.reason}</p>
        </div>
        {onClose && (
          <button type="button" className="btn btn-xs btn-ghost" onClick={onClose} aria-label="收起定界提示">
            <X size={12} aria-hidden /> 收起
          </button>
        )}
      </div>

      {/* 问数背景摘要回显（保留原查数成果，绝不丢失上下文） */}
      {turnContext && (
        <div className="space-y-1.5 rounded-md border bg-bg px-3 py-2.5 text-2xs" data-decision-framing-turn="">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1.5 font-medium text-fg">
              <Database size={12} className="text-[var(--accent)]" aria-hidden />
              已保留本轮问数背景：「{turnContext.question}」
            </span>
            <span className="text-faint">共 {turnContext.query_count} 条实测查询</span>
          </div>
          {turnContext.answer_excerpt && (
            <div className="line-clamp-3 leading-relaxed text-dim">{turnContext.answer_excerpt}</div>
          )}
        </div>
      )}

      {/* 系统观测指标防误用告警 */}
      {framing.observability_warnings.length > 0 && (
        <div
          className="flex items-start gap-2 rounded-md border px-3 py-2 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
            background: 'var(--st-waiting-soft)',
          }}
          data-decision-framing-obs-warn=""
        >
          <AlertTriangle size={14} className="mt-0.5 shrink-0 text-[var(--st-waiting)]" aria-hidden />
          <div className="space-y-0.5 text-fg">
            <div className="font-medium">
              已拦截系统内部观测计数：「{framing.observability_warnings.join('、')}」
            </div>
            <div className="text-dim">
              此类字段用于追踪系统日志或审计操作次数，不宜直接作为花钱拉动的商业目标。请改选下方的经营决策议题或企业受管蓝图。
            </div>
          </div>
        </div>
      )}

      {/* 1. 推荐业务决策议题（一键填入并建模） */}
      {framing.suggested_framings.length > 0 && (
        <div className="space-y-2">
          <div className="text-2xs font-semibold text-fg">
            方式一：点选推荐的业务权衡议题（一键带入上下文建模）
          </div>
          <div className="grid grid-cols-1 gap-2 md:grid-cols-3">
            {framing.suggested_framings.map((item, idx) => {
              const matchedBpId = findBlueprintIdByKey(item.blueprint_key)
              return (
                <button
                  key={idx}
                  type="button"
                  disabled={busy}
                  data-decision-framing-suggestion={idx}
                  className="flex flex-col justify-between gap-2 rounded-md border bg-bg p-3 text-left transition-colors hover:border-[var(--accent)] hover:bg-hover disabled:opacity-60"
                  onClick={() => onSubmitFramedProblem(item.problem, matchedBpId)}
                >
                  <div className="space-y-1">
                    <div className="flex items-center justify-between gap-1.5">
                      <span className="font-semibold text-fg">{item.label}</span>
                      {matchedBpId && (
                        <span className="shrink-0 rounded bg-[var(--st-done-soft)] px-1.5 py-0.5 text-2xs text-[var(--st-done)]">
                          受管蓝图
                        </span>
                      )}
                    </div>
                    <p className="text-2xs leading-relaxed text-dim">{item.problem}</p>
                  </div>
                  <span className="inline-flex items-center gap-1 text-2xs font-medium text-[var(--accent)]">
                    <Sparkles size={11} aria-hidden /> 按此议题生成决策模型 →
                  </span>
                </button>
              )
            })}
          </div>
        </div>
      )}

      {/* 2. 自定义写明要对比的业务行动 */}
      <div className="space-y-2 rounded-md border bg-bg p-3">
        <label className="block space-y-1.5">
          <span className="text-2xs font-semibold text-fg">
            方式二：用一句话写明本次准备权衡的行动方案与约束
          </span>
          <div className="flex flex-col gap-2 sm:flex-row">
            <input
              type="text"
              className="field flex-1 text-xs"
              placeholder="例如：对比周末快闪活动与延长夜间营业对客流与净收益的权衡，预算不超过 8 万元"
              value={customProblem}
              onChange={(e) => setCustomProblem(e.target.value)}
              data-decision-framing-input=""
            />
            <button
              type="button"
              className="btn btn-sm btn-primary shrink-0 justify-center"
              disabled={busy || !customProblem.trim()}
              onClick={() => onSubmitFramedProblem(customProblem.trim())}
              data-decision-framing-submit=""
            >
              {busy ? <Spinner size={12} /> : <Sparkles size={12} aria-hidden />}
              {busy ? '正在生成决策模型…' : '按此议题生成模型'}
            </button>
          </div>
        </label>
      </div>

      {/* 3. 直接选用企业受管决策蓝图 */}
      {bpList.length > 0 && (
        <div className="space-y-2">
          <div className="inline-flex items-center gap-1.5 text-2xs font-semibold text-fg">
            <Layers size={12} className="text-[var(--accent)]" aria-hidden />
            方式三：直接实例化企业受管决策蓝图（已校验公式、量纲与审批角色）
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            {bpList.map((bp) => (
              <button
                key={bp.blueprint_id}
                type="button"
                disabled={busy}
                data-decision-framing-blueprint={bp.blueprint_id}
                className="flex flex-col gap-1 rounded-md border bg-bg px-3 py-2 text-left transition-colors hover:border-[var(--accent)] hover:bg-hover disabled:opacity-60"
                onClick={() => onSelectBlueprint(bp.blueprint_id)}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-fg">{bp.name}</span>
                  {bp.industry && (
                    <span className="shrink-0 rounded border bg-panel px-1.5 py-0.5 text-2xs text-faint">
                      {bp.industry}
                    </span>
                  )}
                </div>
                {bp.description && <p className="line-clamp-2 text-2xs text-dim">{bp.description}</p>}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* 底部透明逃生口：仅用于探索试算 */}
      {onForceDraft && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-2.5 text-2xs text-faint">
          <span>若你仅为内部探索试算，也可跳过定界直接起草沙盘模型（自动锁定 L1 仅参考，禁止审批写回）。</span>
          <button
            type="button"
            className="btn btn-xs btn-ghost text-dim"
            disabled={busy}
            onClick={onForceDraft}
            data-decision-framing-force=""
          >
            仍按当前上下文进入沙盘试算
          </button>
        </div>
      )}
    </div>
  )
}
