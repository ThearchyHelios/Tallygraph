/**
 * 统一入口分流提示卡片集合（供 DecisionsHome 使用）：
 * 覆盖组合优化（通用 LP/MILP 建模 + 降级）、L4 实时闭环控制、原因诊断归因、未来预测与纯查数/汇总五类分流。
 */
import { Link } from 'react-router-dom'
import { ArrowRight, Sliders, X } from 'lucide-react'
import type { IntakeResult } from '../../api/decisions'

export function IntakeNotices({
  intakeResult,
  problemInput,
  activeTurnId,
  intakeBusy,
  isBuilder,
  onClose,
  onPickSuggestion,
  onOpenWorksheet,
  onOpenOptimize,
}: {
  intakeResult: IntakeResult | null
  problemInput: string
  activeTurnId: string | null
  intakeBusy: boolean
  isBuilder: boolean
  onClose: () => void
  onPickSuggestion: (suggestion: string) => void
  onOpenWorksheet: (problem: string, turnId?: string | null, replace?: boolean, degraded?: boolean) => void
  onOpenOptimize?: (problem: string, turnId?: string | null) => void
}) {
  if (!intakeResult) return null

  const effectiveProblem = problemInput || intakeResult.refined_problem

  if (intakeResult.problem_shape === 'combinatorial' && intakeResult.solver_available === false) {
    return (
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
            onClick={onClose}
          >
            <X size={12} />
          </button>
        </div>
        <div className="flex flex-wrap items-center gap-2 pt-1 text-2xs">
          {onOpenOptimize && (
            <button
              type="button"
              className="btn btn-xs btn-primary"
              disabled={intakeBusy}
              onClick={() => onOpenOptimize(effectiveProblem, activeTurnId)}
              data-open-generic-optimize=""
            >
              <Sliders size={11} aria-hidden /> 使用通用优化建模求解（排班 / 配比 / 分配）
            </button>
          )}
          <button
            type="button"
            className="btn btn-xs bg-panel"
            disabled={intakeBusy}
            onClick={() => onOpenWorksheet(effectiveProblem, activeTurnId, false, true)}
            data-downgrade-combinatorial=""
          >
            降级为少量方案对比工作表 <ArrowRight size={11} aria-hidden />
          </button>
          {isBuilder ? (
            <Link to="/decisions/models" className="btn btn-xs btn-ghost">
              前往模型库管理专用求解器
            </Link>
          ) : null}
        </div>
      </div>
    )
  }

  if (intakeResult.problem_shape === 'realtime_control') {
    return (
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
            onClick={onClose}
          >
            <X size={12} />
          </button>
        </div>
        <div className="flex flex-wrap items-center gap-2 pt-1 text-2xs">
          <button
            type="button"
            className="text-dim underline underline-offset-2 hover:text-fg"
            disabled={intakeBusy}
            onClick={() => onOpenWorksheet(effectiveProblem, activeTurnId)}
            data-force-worksheet=""
          >
            如果是离线工艺方案评估，仍按方案对比建立工作表
          </button>
        </div>
      </div>
    )
  }

  if (intakeResult.problem_shape === 'diagnostic') {
    return (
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
            onClick={onClose}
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
                  onClick={() => onPickSuggestion(sug)}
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
            to={`/chat?q=${encodeURIComponent(effectiveProblem)}`}
            className="btn btn-xs btn-primary"
            data-goto-diagnostic-chat=""
          >
            前往「问数据」做异动归因 <ArrowRight size={11} aria-hidden />
          </Link>
          <button
            type="button"
            className="text-dim underline underline-offset-2 hover:text-fg"
            disabled={intakeBusy}
            onClick={() => onOpenWorksheet(effectiveProblem, activeTurnId)}
            data-force-worksheet=""
          >
            仍按方案对比建立工作表
          </button>
        </div>
      </div>
    )
  }

  if (intakeResult.problem_shape === 'forecast') {
    return (
      <div
        className="space-y-2.5 rounded-md border p-3 text-xs"
        style={{
          borderColor: 'color-mix(in srgb, var(--accent) 45%, var(--border))',
          background: 'var(--st-running-soft)',
        }}
        data-forecast-notice=""
      >
        <div className="flex items-start justify-between gap-2">
          <div className="space-y-1">
            <div className="font-semibold text-fg">这属于未来数值预测，建议先在「问数据」生成区间预测</div>
            <div className="leading-relaxed text-dim">{intakeResult.reason}</div>
          </div>
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            aria-label="关闭提示"
            onClick={onClose}
          >
            <X size={12} />
          </button>
        </div>

        {intakeResult.rephrase_suggestions.length > 0 && (
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">或直接点击下方行动决策议题进入方案权衡：</div>
            <div className="flex flex-wrap gap-1.5">
              {intakeResult.rephrase_suggestions.map((sug, idx) => (
                <button
                  key={idx}
                  type="button"
                  className="btn btn-xs bg-panel text-left"
                  disabled={intakeBusy}
                  onClick={() => onPickSuggestion(sug)}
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
            to={`/chat?q=${encodeURIComponent(effectiveProblem)}`}
            className="btn btn-xs btn-primary"
            data-goto-forecast-chat=""
          >
            前往「问数据」运行区间预测 <ArrowRight size={11} aria-hidden />
          </Link>
          <button
            type="button"
            className="text-dim underline underline-offset-2 hover:text-fg"
            disabled={intakeBusy}
            onClick={() => onOpenWorksheet(effectiveProblem, activeTurnId)}
            data-force-worksheet=""
          >
            仍按当前问题建立假设推演工作表
          </button>
        </div>
      </div>
    )
  }

  if (intakeResult.intent === 'not_decision') {
    return (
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
            onClick={onClose}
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
                  onClick={() => onPickSuggestion(sug)}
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
            to={`/chat?q=${encodeURIComponent(effectiveProblem)}`}
            className="font-medium text-[var(--accent)] hover:underline"
          >
            前往「问数据」查数或做汇总 →
          </Link>
          <span className="text-faint">·</span>
          <button
            type="button"
            className="text-dim underline underline-offset-2 hover:text-fg"
            disabled={intakeBusy}
            onClick={() => onOpenWorksheet(effectiveProblem, activeTurnId)}
            data-force-worksheet=""
          >
            仍要以此议题建立假设推演工作表
          </button>
        </div>
      </div>
    )
  }

  return null
}
