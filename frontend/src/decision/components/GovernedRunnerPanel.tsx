/**
 * 路径 B：已选受管决策模型的评估参数表单（供 DecisionsHome 使用）。
 */
import { Play, X } from 'lucide-react'
import type { AutonomyLevel, DecisionModel } from '../../api/decisions'
import { Spinner } from '../../components/ui'
import { AUTONOMY_META } from './format'

export function GovernedRunnerPanel({
  model,
  triggerText,
  onTriggerChange,
  autonomy,
  onAutonomyChange,
  factInputs,
  onFactChange,
  policyInputs,
  onPolicyChange,
  evalRunning,
  onSubmit,
  onClose,
}: {
  model: DecisionModel
  triggerText: string
  onTriggerChange: (v: string) => void
  autonomy: AutonomyLevel
  onAutonomyChange: (v: AutonomyLevel) => void
  factInputs: Record<string, string>
  onFactChange: (key: string, val: string) => void
  policyInputs: Record<string, string>
  onPolicyChange: (key: string, val: string) => void
  evalRunning: boolean
  onSubmit: (e: React.FormEvent) => void
  onClose: () => void
}) {
  return (
    <section
      className="rounded-lg border border-[var(--accent)]/40 bg-panel p-4 space-y-3"
      data-governed-runner={model.model_id}
    >
      <div className="flex flex-wrap items-start justify-between gap-2 border-b pb-2.5">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-sm font-semibold text-fg">{model.title}</span>
            <span className="mono chip">
              {model.model_id}@{model.version}
            </span>
            <span className="chip">{model.industry}</span>
            {model.simulation && model.simulation.distributions.length > 0 ? (
              <span
                className="rounded px-1.5 py-0.5 text-2xs font-medium"
                style={{ color: 'var(--accent)', background: 'var(--st-running-soft)' }}
              >
                含 {model.simulation.trials.toLocaleString('zh-CN')} 次声明压测
              </span>
            ) : (
              <span className="chip">纯确定性求解</span>
            )}
          </div>
          {model.description && <p className="text-xs text-dim">{model.description}</p>}
        </div>
        <button type="button" className="btn btn-xs btn-ghost" onClick={onClose}>
          <X size={12} aria-hidden /> 收起
        </button>
      </div>

      <form className="space-y-3" onSubmit={onSubmit}>
        <div className="grid gap-3 sm:grid-cols-3">
          <label className="space-y-1 text-xs sm:col-span-2">
            <span className="font-medium text-dim">决策触发背景</span>
            <input
              type="text"
              className="field w-full text-xs"
              value={triggerText}
              onChange={(e) => onTriggerChange(e.target.value)}
              data-runner-trigger=""
            />
          </label>
          <label className="space-y-1 text-xs">
            <span className="font-medium text-dim">自动化与审批级别</span>
            <select
              className="field w-full text-xs"
              value={autonomy}
              onChange={(e) => onAutonomyChange(e.target.value as AutonomyLevel)}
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

        {(model.facts?.length ?? 0) > 0 && (
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">业务事实输入</div>
            <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
              {model.facts.map((f) => (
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
                    onChange={(e) => onFactChange(f.key, e.target.value)}
                    placeholder={f.binding ? `自动取数：${f.binding}` : '请输入数值'}
                    data-runner-fact={f.key}
                  />
                  {f.binding ? (
                    <div className="mono truncate text-2xs text-[var(--st-done)]">已绑定 {f.binding}</div>
                  ) : f.hint ? (
                    <div className="truncate text-faint" title={f.hint}>
                      {f.hint}
                    </div>
                  ) : null}
                </label>
              ))}
            </div>
          </div>
        )}

        {(model.policy_defs?.length ?? 0) > 0 && (
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">红线与护栏阈值</div>
            <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
              {model.policy_defs.map((p) => (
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
                    onChange={(e) => onPolicyChange(p.key, e.target.value)}
                  />
                </label>
              ))}
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <span className="text-2xs text-faint">
            审批角色：{model.approver_role} · 审批统一在「应用 → 待办收件箱」签批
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
  )
}
