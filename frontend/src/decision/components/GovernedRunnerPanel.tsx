/**
 * 路径 B：已选受管决策模型的评估参数表单（供 DecisionsHome 使用）。
 */
import { AlertTriangle, CheckCircle2, FlaskConical, Play, Sparkles, X, XCircle } from 'lucide-react'
import type {
  AutonomyLevel,
  ContextTableItem,
  DecisionModel,
  FactSourceKind,
  TurnMappedDetail,
  TurnRejectedMapping,
} from '../../api/decisions'
import { Spinner } from '../../components/ui'
import { RunnerLiveSanityPreview } from './RunnerLiveSanityPreview'
import { TableFactInput } from './TableFactInput'
import { AUTONOMY_META } from './format'

export function isPercentInputField(field: { is_percent?: boolean; unit?: string }): boolean {
  return Boolean(field.is_percent || (field.unit ?? '').trim() === '%')
}

export function formatPercentInputStep(step?: number | null): number | 'any' {
  if (step == null || !Number.isFinite(step) || step <= 0) return 'any'
  return Math.round(step * 10000) / 100
}

export function toPercentDisplay(val: number): string {
  return String(Math.round(val * 10000) / 100)
}

export function buildInitialFactValues(model: DecisionModel): Record<string, string> {
  const out: Record<string, string> = {}
  for (const f of model.facts ?? []) {
    if (f.value_type === 'table') {
      out[f.key] = Array.isArray(f.default) ? JSON.stringify(f.default) : typeof f.default === 'string' ? f.default : '[]'
    } else if (f.default != null) {
      out[f.key] = isPercentInputField(f) && typeof f.default === 'number' ? toPercentDisplay(f.default) : String(f.default)
    } else {
      out[f.key] = ''
    }
  }
  return out
}

export function buildInitialFactSources(model: DecisionModel): Record<string, FactSourceKind> {
  const out: Record<string, FactSourceKind> = {}
  for (const f of model.facts ?? []) {
    if (f.binding) out[f.key] = 'bound'
    else if (f.default != null && (Array.isArray(f.default) ? f.default.length > 0 : String(f.default).trim() !== '')) {
      out[f.key] = 'model_example'
    } else out[f.key] = 'user_entered'
  }
  return out
}

export function buildInitialPolicyValues(model: DecisionModel): Record<string, string> {
  const out: Record<string, string> = {}
  for (const p of model.policy_defs ?? []) {
    const val = model.policy?.[p.key] ?? p.default
    if (val != null) {
      out[p.key] = isPercentInputField(p) && typeof val === 'number' ? toPercentDisplay(val) : String(val)
    } else out[p.key] = ''
  }
  return out
}

const AUTONOMY_RANK: Record<AutonomyLevel, number> = { L1: 1, L2: 2, L3: 3, L4: 4 }

export function allowedAutonomyLevels(model: DecisionModel): AutonomyLevel[] {
  const maxLv = model.max_autonomy ?? model.default_autonomy ?? 'L2'
  const cap = AUTONOMY_RANK[maxLv] ?? 2
  return (['L1', 'L2', 'L3'] as AutonomyLevel[]).filter((lv) => AUTONOMY_RANK[lv] <= cap)
}

const FACT_SOURCE_META: Record<FactSourceKind, { label: string; color: string; bg: string }> = {
  bound: { label: '已取数', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  turn: { label: '问数带入', color: 'var(--accent)', bg: 'var(--st-running-soft)' },
  user_entered: { label: '已手填', color: 'var(--text-dim)', bg: 'var(--bg-elev)' },
  model_example: { label: '示例值', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
}

export function GovernedRunnerPanel({
  model,
  triggerText,
  onTriggerChange,
  autonomy,
  onAutonomyChange,
  factInputs,
  factSources = {},
  onFactChange,
  availableTables = [],
  activeTurnId = null,
  turnPrefillBusy = false,
  turnMissingKeys = [],
  turnMappedDetails = [],
  turnReferenceHints = {},
  turnRejectedMappings = [],
  turnPeriodNote = null,
  turnMappingConfirmed = true,
  onTurnMappingConfirmChange,
  onPrefillFromTurn,
  policyInputs,
  onPolicyChange,
  evalRunning,
  uncoveredActions = [],
  onSwitchToWorksheet,
  onSubmit,
  onClose,
}: {
  model: DecisionModel
  triggerText: string
  onTriggerChange: (v: string) => void
  autonomy: AutonomyLevel
  onAutonomyChange: (v: AutonomyLevel) => void
  factInputs: Record<string, string>
  factSources?: Record<string, FactSourceKind>
  onFactChange: (key: string, val: string, nextSource?: FactSourceKind) => void
  availableTables?: ContextTableItem[]
  activeTurnId?: string | null
  turnPrefillBusy?: boolean
  turnMissingKeys?: string[]
  turnMappedDetails?: TurnMappedDetail[]
  turnReferenceHints?: Record<string, string>
  turnRejectedMappings?: TurnRejectedMapping[]
  turnPeriodNote?: string | null
  turnMappingConfirmed?: boolean
  onTurnMappingConfirmChange?: (confirmed: boolean) => void
  onPrefillFromTurn?: () => Promise<void>
  policyInputs: Record<string, string>
  onPolicyChange: (key: string, val: string) => void
  evalRunning: boolean
  uncoveredActions?: string[]
  onSwitchToWorksheet?: () => void
  onSubmit: (e: React.FormEvent) => void
  onClose: () => void
}) {
  const maxAutonomy = model.max_autonomy ?? model.default_autonomy ?? 'L2'
  const selectableAutonomies = allowedAutonomyLevels(model)
  const effectiveAutonomy = selectableAutonomies.includes(autonomy) ? autonomy : maxAutonomy
  const approverTarget =
    model.approver_groups && model.approver_groups.length > 0
      ? `${model.approver_groups.join('、')} 用户组`
      : '管理员组'
  const exampleRequiredCount = (model.facts ?? []).filter(
    (f) => f.required && (factSources[f.key] ?? 'model_example') === 'model_example' && !f.binding,
  ).length
  const hasMappedMismatch = turnMappedDetails.some(
    (m) => m.dimension_ok === false || m.range_ok === false,
  )
  const needsMappingConfirm = turnMappedDetails.length > 0 && !turnMappingConfirmed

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

      {uncoveredActions.length > 0 && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--st-waiting) 50%, var(--border))',
            background: 'var(--st-waiting-soft)',
          }}
          data-uncovered-actions-banner=""
        >
          <div className="flex items-start gap-2 min-w-0">
            <AlertTriangle size={14} className="mt-0.5 shrink-0" style={{ color: 'var(--st-waiting)' }} aria-hidden />
            <div className="space-y-0.5">
              <div className="font-medium text-fg">
                该模型未覆盖：{uncoveredActions.join('、')}
              </div>
              <div className="text-2xs text-dim">
                当前受管模型仅包含其预设候选方案；如需把上述行动一并纳入权衡，可改用假设推演工作表覆盖全部方案。
              </div>
            </div>
          </div>
          {onSwitchToWorksheet && (
            <button
              type="button"
              className="btn btn-xs shrink-0"
              onClick={onSwitchToWorksheet}
              data-switch-to-worksheet=""
            >
              <FlaskConical size={11} aria-hidden /> 改用工作表推演（覆盖全部方案）
            </button>
          )}
        </div>
      )}

      {activeTurnId && (
        <div
          className="space-y-2 rounded-md border px-3 py-2.5 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--accent) 45%, var(--border))',
            background: 'var(--st-running-soft)',
          }}
          data-turn-prefill-banner=""
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="text-fg">
              已关联问数实测轮次（<span className="mono">{activeTurnId.slice(0, 12)}</span>）
              {turnMissingKeys.length > 0
                ? `；有 ${turnMissingKeys.length} 项必填数据未在问数中匹配或属于效果假设，已留空待您核对补充。`
                : '，实测基准指标已带入，请在下方确认映射关系与单位。'}
            </div>
            {onPrefillFromTurn && (
              <button
                type="button"
                className="btn btn-xs"
                disabled={turnPrefillBusy}
                onClick={() => void onPrefillFromTurn()}
              >
                {turnPrefillBusy ? <Spinner size={11} /> : <Sparkles size={11} aria-hidden />} 重新带入问数数据
              </button>
            )}
          </div>

          {turnPeriodNote && (
            <div
              className="flex items-start gap-1.5 rounded border px-2 py-1.5 text-2xs text-fg"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-waiting) 55%, var(--border))',
                background: 'var(--st-waiting-soft)',
              }}
              data-turn-period-note=""
            >
              <AlertTriangle size={12} className="mt-0.5 shrink-0" style={{ color: 'var(--st-waiting)' }} aria-hidden />
              <span>{turnPeriodNote}</span>
            </div>
          )}

          {(turnMappedDetails.length > 0 || turnRejectedMappings.length > 0) && (
            <div className="rounded border bg-panel p-2 space-y-2" data-turn-mapping-table="">
              <div className="text-2xs font-semibold text-fg">问数带入映射与量纲核对表</div>
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-2xs">
                  <thead>
                    <tr className="border-b text-faint">
                      <th className="py-1 pr-2 font-medium">问数来源列与实测值</th>
                      <th className="py-1 pr-2 font-medium">目标输入项（单位）</th>
                      <th className="py-1 font-medium">量纲与范围校验</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y">
                    {turnMappedDetails.map((m) => {
                      const ok = m.dimension_ok !== false && m.range_ok !== false
                      const valStr =
                        typeof m.value === 'number'
                          ? m.unit === '%'
                            ? `${(m.value * 100).toLocaleString('zh-CN', { maximumFractionDigits: 2 })}%`
                            : m.value.toLocaleString('zh-CN')
                          : String(m.value)
                      return (
                        <tr
                          key={m.fact_key}
                          style={!ok ? { background: 'var(--st-failed-soft)' } : undefined}
                          data-turn-mapped-row={m.fact_key}
                        >
                          <td className="py-1.5 pr-2 text-fg">
                            <span className="font-medium">{m.source_label}</span>
                            <span className="mono ml-1.5 text-dim">= {valStr}</span>
                          </td>
                          <td className="py-1.5 pr-2 text-fg">
                            {m.label}
                            {m.unit ? <span className="ml-1 text-faint">（{m.unit}）</span> : null}
                          </td>
                          <td className="py-1.5">
                            {ok ? (
                              <span className="inline-flex items-center gap-1" style={{ color: 'var(--st-done)' }}>
                                <CheckCircle2 size={11} aria-hidden /> 量纲与范围一致
                              </span>
                            ) : (
                              <span className="inline-flex items-center gap-1 font-medium" style={{ color: 'var(--st-failed)' }}>
                                <XCircle size={11} aria-hidden /> 量纲或范围不匹配
                              </span>
                            )}
                          </td>
                        </tr>
                      )
                    })}
                    {turnRejectedMappings.map((rej, idx) => (
                      <tr
                        key={`${rej.fact_key}-${idx}`}
                        style={{ background: 'var(--st-failed-soft)' }}
                        data-turn-rejected-row={rej.fact_key}
                      >
                        <td className="py-1.5 pr-2 text-fg">
                          {rej.candidate_label} <span className="mono text-dim">= {String(rej.candidate_value)}</span>
                        </td>
                        <td className="py-1.5 pr-2 text-fg">{rej.label}</td>
                        <td className="py-1.5 font-medium" style={{ color: 'var(--st-failed)' }}>
                          已拦截：{rej.reason}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {turnMappedDetails.length > 0 && onTurnMappingConfirmChange && (
                <label className="flex items-center gap-2 pt-1 text-2xs font-medium text-fg cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={turnMappingConfirmed}
                    onChange={(e) => onTurnMappingConfirmChange(e.target.checked)}
                    data-turn-mapping-confirm=""
                  />
                  <span>我已核对以上问数带入映射、周期口径与字段单位，确认无误</span>
                </label>
              )}
            </div>
          )}
        </div>
      )}

      {exampleRequiredCount > 0 && (
        <div
          className="flex items-start gap-2 rounded-md border px-3 py-2 text-xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--st-waiting) 50%, var(--border))',
            background: 'var(--st-waiting-soft)',
          }}
          data-example-facts-banner=""
        >
          <AlertTriangle size={14} className="mt-0.5 shrink-0" style={{ color: 'var(--st-waiting)' }} aria-hidden />
          <div className="text-2xs text-fg leading-relaxed">
            当前仍有 <strong>{exampleRequiredCount}</strong> 项必填输入为模型示例值。可以直接运行试算，但结果会限定为仅供参考，不能提交审批；请修改为真实数据或绑定口径后再发起正式评估。
          </div>
        </div>
      )}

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
            <span className="font-medium text-dim">
              审批与执行方式（上限：{AUTONOMY_META[maxAutonomy]?.label ?? maxAutonomy}）
            </span>
            <select
              className="field w-full text-xs"
              value={effectiveAutonomy}
              onChange={(e) => onAutonomyChange(e.target.value as AutonomyLevel)}
              data-runner-autonomy=""
            >
              {selectableAutonomies.map((lv) => (
                <option key={lv} value={lv}>
                  {AUTONOMY_META[lv].label}
                </option>
              ))}
            </select>
          </label>
        </div>

        {(model.facts?.length ?? 0) > 0 && (
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">业务事实输入</div>
            <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
              {model.facts.map((f) => {
                const isPct = isPercentInputField(f)
                const isTable = f.value_type === 'table'
                const isJsonText = f.value_type === 'string' && f.key.endsWith('_json')
                const srcKind: FactSourceKind = factSources[f.key] ?? (f.binding ? 'bound' : 'user_entered')
                const srcMeta = FACT_SOURCE_META[srcKind]
                const isMissingFromTurn = turnMissingKeys.includes(f.key) && !(factInputs[f.key] ?? '').trim()
                if (isTable) {
                  return (
                    <div
                      key={f.key}
                      className="space-y-1.5 rounded border bg-bg p-2.5 text-2xs sm:col-span-2 lg:col-span-3"
                    >
                      <div className="flex items-center justify-between gap-1">
                        <span className="font-medium text-fg">
                          {f.label}
                          {f.required && <span className="ml-0.5 text-[var(--st-failed)]">*</span>}
                        </span>
                        <span
                          className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                          style={{ color: srcMeta.color, background: srcMeta.bg }}
                          data-fact-source={srcKind}
                        >
                          {srcMeta.label}
                        </span>
                      </div>
                      <TableFactInput
                        fact={f}
                        valueJson={factInputs[f.key] ?? '[]'}
                        sourceKind={srcKind}
                        availableTables={availableTables}
                        hasTurn={Boolean(activeTurnId)}
                        onImportFromTurn={onPrefillFromTurn}
                        onChange={(nextJson, nextSrc) => onFactChange(f.key, nextJson, nextSrc)}
                      />
                    </div>
                  )
                }
                return (
                  <label
                    key={f.key}
                    className={`space-y-1 rounded border bg-bg p-2 text-2xs ${isJsonText ? 'sm:col-span-2 lg:col-span-3' : ''}`}
                    style={isMissingFromTurn ? { borderColor: 'var(--st-waiting)' } : undefined}
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-medium text-fg">
                        {f.label}
                        {f.required && <span className="ml-0.5 text-[var(--st-failed)]">*</span>}
                      </span>
                      <div className="flex items-center gap-1">
                        <span
                          className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                          style={{ color: srcMeta.color, background: srcMeta.bg }}
                          data-fact-source={srcKind}
                        >
                          {isMissingFromTurn ? '待补充' : srcMeta.label}
                        </span>
                        {(f.unit || isPct) && <span className="text-faint">{isPct ? '%' : f.unit}</span>}
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {isJsonText ? (
                        <textarea
                          rows={f.key === 'jobs_json' ? 4 : 2}
                          className="field mono w-full py-1 text-2xs"
                          value={factInputs[f.key] ?? ''}
                          onChange={(e) => onFactChange(f.key, e.target.value, 'user_entered')}
                          placeholder={f.hint || '请输入合法 JSON 数组'}
                          data-runner-fact={f.key}
                        />
                      ) : (
                        <input
                          type={f.value_type === 'string' ? 'text' : 'number'}
                          step={isPct ? formatPercentInputStep(f.step) : (f.step ?? 'any')}
                          className="field w-full py-1 text-xs"
                          value={factInputs[f.key] ?? ''}
                          onChange={(e) => onFactChange(f.key, e.target.value, 'user_entered')}
                          placeholder={f.binding ? `自动取数：${f.binding}` : isMissingFromTurn ? '需补充真实业务数据' : isPct ? '输入百分数，如 15' : '请输入数值'}
                          data-runner-fact={f.key}
                          data-percent-input={isPct ? 'true' : undefined}
                        />
                      )}
                      {isPct && <span className="shrink-0 text-xs font-medium text-dim">%</span>}
                    </div>
                    {turnReferenceHints[f.key] ? (
                      <div
                        className="rounded border px-1.5 py-1 text-2xs text-fg leading-snug"
                        style={{
                          borderColor: 'color-mix(in srgb, var(--accent) 35%, var(--border))',
                          background: 'var(--st-running-soft)',
                        }}
                        data-fact-reference-hint={f.key}
                      >
                        {turnReferenceHints[f.key]}
                      </div>
                    ) : f.binding ? (
                      <div className="mono truncate text-2xs text-[var(--st-done)]">已绑定 {f.binding}</div>
                    ) : f.hint ? (
                      <div className="truncate text-faint" title={f.hint}>
                        {f.hint}
                      </div>
                    ) : null}
                  </label>
                )
              })}
            </div>
          </div>
        )}

        {(model.policy_defs?.length ?? 0) > 0 && (
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">红线与护栏阈值</div>
            <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
              {model.policy_defs.map((p) => {
                const isPct = isPercentInputField(p)
                return (
                  <label key={p.key} className="space-y-1 rounded border bg-bg p-2 text-2xs">
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-medium text-fg">{p.label}</span>
                      {(p.unit || isPct) && <span className="text-faint">{isPct ? '%' : p.unit}</span>}
                    </div>
                    <div className="flex items-center gap-1.5">
                      <input
                        type="number"
                        step={isPct ? formatPercentInputStep(p.step) : (p.step ?? 'any')}
                        className="field w-full py-1 text-xs"
                        value={policyInputs[p.key] ?? ''}
                        onChange={(e) => onPolicyChange(p.key, e.target.value)}
                        placeholder={isPct ? '输入百分数，如 12' : '请输入数值'}
                        data-runner-policy={p.key}
                        data-percent-input={isPct ? 'true' : undefined}
                      />
                      {isPct && <span className="shrink-0 text-xs font-medium text-dim">%</span>}
                    </div>
                  </label>
                )
              })}
            </div>
          </div>
        )}

        <RunnerLiveSanityPreview model={model} factInputs={factInputs} policyInputs={policyInputs} />

        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <span className="text-2xs text-faint">
            审批角色：{model.approver_role} · 将发送给：{approverTarget}（
            {model.approval_policy === 'all' ? '全部会签' : '任一人签批'}）
          </span>
          <button
            type="submit"
            className="btn btn-primary btn-sm"
            disabled={evalRunning || hasMappedMismatch || needsMappingConfirm}
            title={
              hasMappedMismatch
                ? '存在量纲或范围不匹配的带入映射，请修正后再评估'
                : needsMappingConfirm
                  ? '请先勾选确认上方的问数带入映射核对表'
                  : undefined
            }
            data-runner-submit=""
          >
            {evalRunning ? <Spinner size={12} /> : <Play size={12} aria-hidden />}
            {evalRunning ? '后台评估中…' : needsMappingConfirm ? '请先确认带入映射' : '运行受管评估'}
          </button>
        </div>
      </form>
    </section>
  )
}
