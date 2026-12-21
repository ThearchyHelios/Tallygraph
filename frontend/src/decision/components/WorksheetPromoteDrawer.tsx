/**
 * 构建者将工作表升级为受管决策模型草稿的表单抽屉（供 WorksheetView 使用）。
 *
 * 包含：
 * 1. 通俗业务说明：「升级为受管模型」的含义、与工作表沙盘的区别及升级后的三项治理能力；
 * 2. 「智能识别语义指标与治理配置」一键建议按钮：自动匹配目录受管口径（metric://）、
 *    领域、审批角色与硬约束，并给出匹配原因与量纲校验，全部由人工逐项核对确认后才创建草稿。
 */
import { useState } from 'react'
import { ArrowUpRight, CheckCircle2, HelpCircle, Sparkles } from 'lucide-react'
import { api } from '../../api/client'
import type {
  ContextMetricItem,
  FactRoleKind,
  WorksheetParameter,
  WorksheetPromotionSuggestion,
} from '../../api/decisions'
import { Spinner, toast } from '../../components/ui'

const ROLE_LABELS: Record<FactRoleKind, { label: string; color: string; bg: string }> = {
  historical_fact: { label: '实测基线', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  effect_assumption: { label: '效果假设', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
  business_param: { label: '业务参数', color: 'var(--text-dim)', bg: 'var(--bg-elev)' },
}

export function WorksheetPromoteDrawer({
  worksheetId,
  parameters,
  catalogMetrics,
  title,
  onTitleChange,
  industry,
  onIndustryChange,
  approver,
  onApproverChange,
  constraints,
  onConstraintsChange,
  bindings,
  onBindingChange,
  promoting,
  onSubmit,
  onCancel,
}: {
  worksheetId: string
  parameters: WorksheetParameter[]
  catalogMetrics: ContextMetricItem[]
  title: string
  onTitleChange: (v: string) => void
  industry: string
  onIndustryChange: (v: string) => void
  approver: string
  onApproverChange: (v: string) => void
  constraints: string
  onConstraintsChange: (v: string) => void
  bindings: Record<string, string>
  onBindingChange: (key: string, val: string) => void
  promoting: boolean
  onSubmit: (e: React.FormEvent) => void
  onCancel: () => void
}) {
  const [suggesting, setSuggesting] = useState(false)
  const [suggestion, setSuggestion] = useState<WorksheetPromotionSuggestion | null>(null)
  const [humanConfirmed, setHumanConfirmed] = useState(true)

  const handleAutoSuggest = async () => {
    setSuggesting(true)
    try {
      const res = await api.decisions.suggestWorksheetPromotion(worksheetId, { use_llm: true })
      setSuggestion(res)
      if (res.title) onTitleChange(res.title)
      if (res.industry) onIndustryChange(res.industry)
      if (res.approver_role) onApproverChange(res.approver_role)
      if (res.suggested_hard_constraints.length > 0) {
        onConstraintsChange(res.suggested_hard_constraints.map((c) => c.expr).join('\n'))
      }
      for (const p of parameters) {
        const matched = res.suggested_bindings.find((b) => b.param_key === p.key)
        if (matched && matched.recommended && matched.dimension_ok) {
          onBindingChange(p.key, matched.binding)
        } else {
          onBindingChange(p.key, '')
        }
      }
      setHumanConfirmed(false)
      toast.ok('已生成语义指标与治理配置建议，请逐项核对确认')
    } catch (err) {
      toast.error(err)
    } finally {
      setSuggesting(false)
    }
  }

  const bindingByParam = new Map(
    (suggestion?.suggested_bindings ?? []).map((b) => [b.param_key, b]),
  )
  const unmatchedByParam = new Map(
    (suggestion?.unmatched_params ?? []).map((u) => [u.param_key, u]),
  )

  return (
    <section
      className="rounded-lg border border-[var(--accent)] bg-panel p-4 space-y-3.5"
      data-promote-drawer=""
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs font-semibold text-fg">将当前推演工作表升级为受管决策模型草稿</div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={suggesting || promoting}
            onClick={() => void handleAutoSuggest()}
            data-promote-ai-suggest=""
          >
            {suggesting ? <Spinner size={11} /> : <Sparkles size={11} aria-hidden />}
            {suggesting ? '正在识别语义指标与约束…' : '智能识别语义指标与治理配置'}
          </button>
          <button type="button" className="btn btn-xs btn-ghost" onClick={onCancel}>
            取消
          </button>
        </div>
      </div>

      {/* 通俗概念说明：让业务用户明白「升级为受管模型」的意义 */}
      <div
        className="rounded-md border px-3 py-2.5 text-2xs space-y-1.5 leading-relaxed"
        style={{
          borderColor: 'color-mix(in srgb, var(--accent) 35%, var(--border))',
          background: 'var(--st-running-soft)',
        }}
        data-promote-explainer=""
      >
        <div className="flex items-center gap-1.5 font-semibold text-fg">
          <HelpCircle size={13} className="text-[var(--accent)] shrink-0" aria-hidden />
          <span>「升级为受管模型」是什么意思？</span>
        </div>
        <p className="text-fg">
          当前工作表是针对本次问题的<strong>临时推演沙盘</strong>（调假设、看敏感性，不走正式审批）。升级为受管模型后，这套已验证的公式、约束与方案会沉淀为团队可复用的<strong>标准决策模板</strong>，具备三项治理能力：
        </p>
        <ul className="grid gap-1 sm:grid-cols-3 text-dim">
          <li className="rounded border bg-panel px-2 py-1.5">
            <strong className="text-fg">1. 自动按口径取数</strong>
            <div>绑定受管语义指标（metric://）后，下次评估自动拉取最新实测值，不用手工重填。</div>
          </li>
          <li className="rounded border bg-panel px-2 py-1.5">
            <strong className="text-fg">2. 分级审批与封存</strong>
            <div>按审批角色发起待办签批，并生成带 SHA-256 防篡改凭证的正式决策单。</div>
          </li>
          <li className="rounded border bg-panel px-2 py-1.5">
            <strong className="text-fg">3. 事后复盘校准</strong>
            <div>落地后可回填真实业务指标，自动追踪预测偏差并提示校准模型参数。</div>
          </li>
        </ul>
        <div className="text-faint">
          说明：点击「智能识别」仅自动填充建议供您审阅，不会直接生效；本次提交只会创建<strong>草稿</strong>，可在受管模型库复核后再发布。
        </div>
      </div>

      {suggestion && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-3 py-2 text-2xs"
          data-promote-suggestion-summary=""
        >
          <div className="flex items-center gap-1.5 text-fg">
            <CheckCircle2 size={13} style={{ color: 'var(--st-done)' }} aria-hidden />
            <span>{suggestion.summary}</span>
          </div>
          <span className="chip shrink-0">
            {suggestion.generated_by === 'llm' ? '模型语义识别 · 已通过目录与量纲校验' : '确定性语义规则匹配'}
          </span>
        </div>
      )}

      <form className="space-y-3" onSubmit={onSubmit}>
        <div className="grid gap-3 sm:grid-cols-3">
          <label className="space-y-1 text-2xs">
            <span className="font-medium text-dim">模型名称</span>
            <input
              type="text"
              className="field w-full text-xs"
              value={title}
              onChange={(e) => onTitleChange(e.target.value)}
              required
              data-promote-title=""
            />
          </label>
          <label className="space-y-1 text-2xs">
            <span className="font-medium text-dim">所属业务领域</span>
            <input
              type="text"
              className="field w-full text-xs"
              value={industry}
              onChange={(e) => onIndustryChange(e.target.value)}
              data-promote-industry=""
            />
          </label>
          <label className="space-y-1 text-2xs">
            <span className="font-medium text-dim">默认审批角色</span>
            <input
              type="text"
              className="field w-full text-xs"
              value={approver}
              onChange={(e) => onApproverChange(e.target.value)}
              data-promote-approver=""
            />
          </label>
        </div>

        <div className="space-y-1.5" data-promote-bindings-list="">
          <div className="flex flex-wrap items-center justify-between gap-2 text-2xs">
            <span className="font-medium text-dim">
              参数与受管语义指标绑定（实测基线建议绑定自动取数；效果假设建议留空手工填报）
            </span>
            {catalogMetrics.length === 0 && (
              <span className="text-faint">当前目录暂无可绑定指标，评估时将由业务人员手工输入</span>
            )}
          </div>
          <div className="space-y-1.5">
            {parameters.map((p) => {
              const sugB = bindingByParam.get(p.key)
              const sugU = unmatchedByParam.get(p.key)
              const roleKey: FactRoleKind =
                sugB?.param_role ??
                sugU?.param_role ??
                (p.provenance === 'measured' ? 'historical_fact' : 'business_param')
              const roleMeta = ROLE_LABELS[roleKey]
              const curBinding = bindings[p.key] ?? ''
              return (
                <div
                  key={p.key}
                  className="rounded border bg-bg px-2.5 py-2 text-2xs space-y-1"
                  data-promote-binding-row={p.key}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                      <span className="font-medium text-fg">{p.label}</span>
                      <span
                        className="whitespace-nowrap rounded px-1.5 py-0.5 text-[10px] font-medium"
                        style={{ color: roleMeta.color, background: roleMeta.bg }}
                      >
                        {roleMeta.label}
                      </span>
                      {p.unit && <span className="text-faint">（{p.unit}）</span>}
                    </div>
                    <div className="flex items-center gap-2">
                      {sugB && sugB.dimension_ok && (
                        <label className="inline-flex items-center gap-1 text-2xs text-dim cursor-pointer select-none">
                          <input
                            type="checkbox"
                            checked={curBinding === sugB.binding}
                            onChange={(e) => onBindingChange(p.key, e.target.checked ? sugB.binding : '')}
                            data-promote-binding-toggle={p.key}
                          />
                          <span>采用推荐</span>
                        </label>
                      )}
                      <select
                        className="field w-56 py-0.5 text-2xs"
                        value={curBinding}
                        onChange={(e) => onBindingChange(p.key, e.target.value)}
                        aria-label={`${p.label} 绑定语义指标`}
                        data-promote-binding-select={p.key}
                      >
                        <option value="">暂不绑定（评估时手工填）</option>
                        {catalogMetrics.map((m) => (
                          <option key={m.key} value={`metric://${m.key}`}>
                            {m.name}（{m.key}）
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>
                  {sugB ? (
                    <div className="flex flex-wrap items-center gap-1.5 text-dim">
                      <span
                        className="font-medium"
                        style={{ color: sugB.dimension_ok ? 'var(--st-done)' : 'var(--st-failed)' }}
                      >
                        {sugB.already_bound ? '工作表已关联' : '推荐绑定'} · {sugB.dimension_ok ? '量纲一致' : '量纲存疑'}
                      </span>
                      <span>：{sugB.reason}</span>
                    </div>
                  ) : sugU ? (
                    <div className="text-faint">{sugU.reason}</div>
                  ) : null}
                </div>
              )
            })}
          </div>
        </div>

        <label className="block space-y-1 text-2xs">
          <span className="font-medium text-dim">硬约束表达式（每行一条，例如 line_utilization &lt;= 1.0）</span>
          <textarea
            rows={2}
            className="field mono w-full text-xs"
            value={constraints}
            onChange={(e) => onConstraintsChange(e.target.value)}
            placeholder="line_utilization <= 1.0"
            data-promote-constraints=""
          />
        </label>

        {suggestion && (
          <label className="flex items-center gap-2 rounded border bg-elev px-2.5 py-2 text-2xs font-medium text-fg cursor-pointer select-none">
            <input
              type="checkbox"
              checked={humanConfirmed}
              onChange={(e) => setHumanConfirmed(e.target.checked)}
              data-promote-human-confirm=""
            />
            <span>我已逐项核对以上模型名称、审批角色、语义指标绑定与硬约束，确认创建受管模型草稿</span>
          </label>
        )}

        <div className="flex justify-end gap-2">
          <button type="button" className="btn btn-xs btn-ghost" onClick={onCancel}>
            取消
          </button>
          <button
            type="submit"
            className="btn btn-xs btn-primary"
            disabled={promoting || (Boolean(suggestion) && !humanConfirmed)}
            data-promote-submit=""
          >
            {promoting ? <Spinner size={11} /> : <ArrowUpRight size={11} aria-hidden />}
            {suggestion && !humanConfirmed ? '请先勾选核对确认' : '确认并创建受管模型草稿'}
          </button>
        </div>
      </form>
    </section>
  )
}
