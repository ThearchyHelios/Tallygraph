/**
 * 决策模型草案可视化核对卡（Draft Review Workspace）。
 *
 * 针对一线业务用户与企业高管双视角优化：
 * - 清晰区分「已查证真实业务事实」与「待业务确认的参考假设」；
 * - 所有输入均使用本地字符串缓冲（退格可正常清空，不会回弹 0）；
 * - 百分比假设按人类习惯显示为百分数（如 18%），提交时自动换算为小数并防 2000% 误输；
 * - 直接暴露可编辑的「硬约束红线」（如单次行动预算红线上限），防止后台隐藏红线误杀可行方案；
 * - 展示每个候选方案的关键量化杠杆参数，防止方案文字与底层数值脱节。
 */
import { useEffect, useState } from 'react'
import { AlertTriangle, CheckCircle2, Code2, Database, Play, Scale, ShieldAlert, Sparkles, X } from 'lucide-react'
import type {
  HarnessDecisionDraftResult,
  HarnessDecisionEditableFact,
  HarnessDecisionEditableOption,
  HarnessDecisionEditablePolicy,
  HarnessDecisionTurnContext,
} from '../api/harness'
import { Spinner } from '../components/ui'

export interface DecisionDraftCardProps {
  draft: HarnessDecisionDraftResult
  turnContext?: HarnessDecisionTurnContext | null
  editableFacts: HarnessDecisionEditableFact[]
  editablePolicy: HarnessDecisionEditablePolicy[]
  editableOptions: HarnessDecisionEditableOption[]
  mcTrials: number
  running: boolean
  assumptionsAttested?: boolean
  allowNegativeRoiSubsidy?: boolean
  onChangeAssumptionsAttested?: (attested: boolean) => void
  onChangeAllowNegativeRoiSubsidy?: (allow: boolean) => void
  onChangeFactValue: (key: string, value: number) => void
  onChangePolicyValue: (key: string, value: number) => void
  onChangeOptionSummary: (optionId: string, summary: string) => void
  onRunConfirmed: () => void
  onClose: () => void
}

const SOURCE_BADGE: Record<string, { label: string; cls: string }> = {
  governed_blueprint: {
    label: '企业受管决策蓝图（已审公式与量纲）',
    cls: 'border-[var(--st-done)]/40 bg-[var(--st-done-soft)] text-[var(--st-done)]',
  },
  llm_semantic_plus_deterministic_ast: {
    label: 'AI 语义建模 + 确定性引擎验证',
    cls: 'border-[var(--accent)]/40 bg-accent-soft/20 text-[var(--accent)]',
  },
  data_statistical_model: {
    label: '实测数据统计拟合建模',
    cls: 'border-[var(--st-done)]/40 bg-[var(--st-done-soft)] text-[var(--st-done)]',
  },
  template_fallback: {
    label: '跨行业结构化建模草案',
    cls: 'border-[var(--border)] bg-bg text-dim',
  },
}

function isPercentField(f: { key: string; unit?: string; is_percent?: boolean }): boolean {
  if (f.is_percent) return true
  const u = (f.unit ?? '').trim()
  if (u === '%' || u === '比例') return true
  return f.key.endsWith('_pct') || f.key.endsWith('_rate')
}

function formatInputInitial(val: number, asPercent: boolean): string {
  if (!Number.isFinite(val)) return ''
  const v = asPercent ? Number((val * 100).toFixed(2)) : val
  return String(v)
}

export function DecisionDraftCard({
  draft,
  turnContext,
  editableFacts,
  editablePolicy,
  editableOptions,
  mcTrials,
  running,
  assumptionsAttested = false,
  allowNegativeRoiSubsidy = false,
  onChangeAssumptionsAttested,
  onChangeAllowNegativeRoiSubsidy,
  onChangeFactValue,
  onChangePolicyValue,
  onChangeOptionSummary,
  onRunConfirmed,
  onClose,
}: DecisionDraftCardProps) {
  const badge = SOURCE_BADGE[draft.modeling_source ?? 'template_fallback'] ?? SOURCE_BADGE.template_fallback
  const req = draft.decision_request ?? {}
  const reqFacts = (req.facts as Record<string, unknown>) ?? {}
  const formulas = (reqFacts.metric_formulas as Record<string, string>) ?? {}
  const hardConstraints = Array.isArray(req.hard_constraints) ? (req.hard_constraints as string[]) : []
  const contextRefs = Array.isArray(req.context_refs) ? (req.context_refs as string[]) : []
  const activeTurn = draft.turn_context ?? turnContext ?? null
  const groundedFacts = editableFacts.filter((f) => !f.is_assumption)
  const assumptionFacts = editableFacts.filter((f) => f.is_assumption)

  // 本地字符串缓冲：允许退格清空，避免受控数字输入回弹 0
  const [factInputs, setFactInputs] = useState<Record<string, string>>({})
  const [policyInputs, setPolicyInputs] = useState<Record<string, string>>({})

  useEffect(() => {
    const nextF: Record<string, string> = {}
    for (const ef of editableFacts) {
      nextF[ef.key] = formatInputInitial(ef.value, isPercentField(ef))
    }
    setFactInputs(nextF)
    const nextP: Record<string, string> = {}
    for (const ep of editablePolicy) {
      nextP[ep.key] = formatInputInitial(ep.value, isPercentField(ep))
    }
    setPolicyInputs(nextP)
    // 仅在切换新草案时重置本地输入框缓冲
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft])

  // 当预算上调触发父级自动抬高预算红线时，同步红线输入框显示
  useEffect(() => {
    setPolicyInputs((prev) => {
      const next = { ...prev }
      for (const ep of editablePolicy) {
        const expected = formatInputInitial(ep.value, isPercentField(ep))
        const curNum = Number(prev[ep.key])
        if (prev[ep.key] === undefined || (Number.isFinite(curNum) && Math.abs(curNum - Number(expected)) > 1e-6)) {
          next[ep.key] = expected
        }
      }
      return next
    })
  }, [editablePolicy])

  return (
    <div
      className="space-y-4 rounded-lg border border-[var(--accent)]/40 bg-panel p-4 text-xs shadow-sm"
      data-decision-draft-card=""
    >
      {/* 顶栏：模型标题、建模来源与审阅提示 */}
      <div className="flex flex-wrap items-start justify-between gap-2 border-b pb-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Scale size={15} className="text-[var(--accent)]" aria-hidden />
            <h2 className="text-sm font-semibold text-fg">{draft.archetype_label}</h2>
            <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-2xs font-medium ${badge.cls}`}>
              <Sparkles size={10} aria-hidden />
              {badge.label}
              {draft.model_name ? `（${draft.model_name}）` : ''}
            </span>
          </div>
          <p className="text-2xs text-dim">
            {String(req.trigger_event || '请核对以下已查证数据与业务参考假设，确认无误后交由确定性数学引擎执行推演。')}
          </p>
        </div>
        <button
          type="button"
          className="btn btn-xs btn-ghost"
          onClick={onClose}
          aria-label="收起模型核对卡"
        >
          <X size={12} aria-hidden /> 关闭
        </button>
      </div>

      {/* 问数上下文证据回显 */}
      {activeTurn && (
        <div className="space-y-1.5 rounded-md border bg-bg px-3 py-2.5 text-2xs" data-decision-draft-turn-context="">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1.5 font-medium text-fg">
              <Database size={12} className="text-[var(--accent)]" aria-hidden />
              已关联问数上下文：{activeTurn.question}
            </span>
            <span className="text-faint">
              共 {activeTurn.query_count} 条实测查询
              {activeTurn.tables.length > 0 ? ` · 涉及表：${activeTurn.tables.join('、')}` : ''}
            </span>
          </div>
          {activeTurn.answer_excerpt && (
            <div className="line-clamp-2 leading-relaxed text-dim">{activeTurn.answer_excerpt}</div>
          )}
          {activeTurn.numeric_highlights.length > 0 && (
            <div className="flex flex-wrap gap-1.5 pt-0.5">
              {activeTurn.numeric_highlights.slice(0, 4).map((h, i) => (
                <span key={i} className="rounded border bg-panel px-1.5 py-0.5 text-fg">
                  {h.source}.{h.column}：均值 <span className="tnum font-medium">{h.mean.toLocaleString('zh-CN')}</span>
                  {h.count > 1 ? `（共 ${h.count} 行）` : ''}
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 诚实提示：是否包含待确认参考假设 */}
      {draft.needs_fact_confirmation && (
        <div className="flex items-start gap-2 rounded-md border border-[var(--warn)]/40 bg-[var(--st-waiting-soft)] px-3 py-2 text-2xs text-fg">
          <AlertTriangle size={14} className="mt-0.5 shrink-0 text-[var(--st-waiting)]" aria-hidden />
          <div className="space-y-0.5">
            <div className="font-medium">以下标有「参考假设」的参数尚未绑定实测数据，请在推演前核对或修改为真实业务值</div>
            <div className="text-dim">确定性求解器将严格按你确认后的数值与公式执行，绝不隐式篡改或编造结果。</div>
          </div>
        </div>
      )}

      {/* 一、已查证真实事实 + 待确认业务假设（可编辑带单位表单） */}
      {editableFacts.length > 0 && (
        <div className="space-y-2.5">
          <div className="flex items-center justify-between text-2xs">
            <span className="font-semibold text-fg">
              1. 核对基准事实与业务假设（已查证 {groundedFacts.length} 项 · 参考假设 {assumptionFacts.length} 项）
            </span>
            {draft.approver_role && <span className="text-faint">建议审批角色：{draft.approver_role}</span>}
          </div>
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            {editableFacts.map((ef) => {
              const pct = isPercentField(ef)
              const rawVal = factInputs[ef.key] ?? formatInputInitial(ef.value, pct)
              const parsed = rawVal.trim() === '' ? Number.NaN : Number(rawVal)
              const pctExtreme = pct && Number.isFinite(parsed) && Math.abs(parsed) > 200
              return (
                <label
                  key={ef.key}
                  className="block space-y-1 rounded-md border bg-bg p-2.5"
                  data-draft-fact-input={ef.key}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-medium text-fg">{ef.label}</span>
                    {ef.is_assumption ? (
                      <span className="shrink-0 rounded bg-[var(--st-waiting-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-waiting)]">
                        参考假设
                      </span>
                    ) : (
                      <span className="inline-flex shrink-0 items-center gap-0.5 rounded bg-[var(--st-done-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-done)]">
                        <CheckCircle2 size={10} aria-hidden /> 已查证
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <input
                      type="number"
                      step="any"
                      className="field mono flex-1 text-xs"
                      value={rawVal}
                      onChange={(e) => {
                        const s = e.target.value
                        setFactInputs((prev) => ({ ...prev, [ef.key]: s }))
                        if (s.trim() === '') return
                        const n = Number(s)
                        if (Number.isFinite(n)) {
                          onChangeFactValue(ef.key, pct ? Number((n / 100).toFixed(6)) : n)
                        }
                      }}
                    />
                    {(pct || ef.unit) && (
                      <span className="shrink-0 text-2xs font-medium text-dim">{pct ? '%' : ef.unit}</span>
                    )}
                  </div>
                  {pctExtreme && (
                    <div className="text-2xs text-[var(--warn)]">
                      当前填写为 {parsed}%，请确认是否偏高（如 +20% 直接输入 20 即可）。
                    </div>
                  )}
                  <div className="text-2xs text-faint">
                    来源：{ef.source || '业务输入'}
                    {ef.hint ? ` · ${ef.hint}` : ''}
                  </div>
                </label>
              )
            })}
          </div>
        </div>
      )}

      {/* 二、显式硬约束红线（透明可见、可直接调整，避免后台隐藏红线误判不可行） */}
      {editablePolicy.length > 0 && (
        <div className="space-y-2">
          <div className="inline-flex items-center gap-1.5 text-2xs font-semibold text-fg">
            <ShieldAlert size={12} className="text-[var(--warn)]" aria-hidden />
            2. 核对硬约束红线（超过红线的方案将被系统标为不可行）
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            {editablePolicy.map((ep) => {
              const pct = isPercentField(ep)
              const rawVal = policyInputs[ep.key] ?? formatInputInitial(ep.value, pct)
              return (
                <label
                  key={ep.key}
                  className="block space-y-1 rounded-md border bg-bg p-2.5"
                  data-draft-policy-input={ep.key}
                >
                  <span className="font-medium text-fg">{ep.label}</span>
                  <div className="flex items-center gap-1.5">
                    <input
                      type="number"
                      step="any"
                      className="field mono flex-1 text-xs"
                      value={rawVal}
                      onChange={(e) => {
                        const s = e.target.value
                        setPolicyInputs((prev) => ({ ...prev, [ep.key]: s }))
                        if (s.trim() === '') return
                        const n = Number(s)
                        if (Number.isFinite(n)) {
                          onChangePolicyValue(ep.key, pct ? Number((n / 100).toFixed(6)) : n)
                        }
                      }}
                    />
                    {(pct || ep.unit) && (
                      <span className="shrink-0 text-2xs font-medium text-dim">{pct ? '%' : ep.unit}</span>
                    )}
                  </div>
                  {ep.hint && <div className="text-2xs text-faint">{ep.hint}</div>}
                </label>
              )
            })}
          </div>
        </div>
      )}

      {/* 三、候选行动方案核对（含基线对照方案与量化杠杆参数透明展示） */}
      {editableOptions.length > 0 && (
        <div className="space-y-2">
          <div className="font-semibold text-2xs text-fg">
            {editablePolicy.length > 0 ? '3.' : '2.'} 候选行动方案对照（共 {editableOptions.length} 个，含维持现状基线）
          </div>
          <div className="grid grid-cols-1 gap-2">
            {editableOptions.map((opt) => {
              const paramPairs = Object.entries(opt.params ?? {}).filter(([k]) => !k.startsWith('_'))
              return (
                <div
                  key={opt.option_id}
                  className="space-y-1.5 rounded-md border bg-bg px-3 py-2"
                  data-draft-option={opt.option_id}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="mono rounded bg-panel px-1.5 py-0.5 text-2xs font-semibold text-fg">
                      {opt.option_id}
                    </span>
                    {opt.is_baseline && (
                      <span className="rounded border px-1.5 py-0.5 text-2xs text-dim">基线对照</span>
                    )}
                    <input
                      type="text"
                      aria-label={`编辑方案 ${opt.option_id} 描述`}
                      className="field min-w-0 flex-1 py-1 text-xs"
                      value={opt.summary}
                      onChange={(e) => onChangeOptionSummary(opt.option_id, e.target.value)}
                    />
                  </div>
                  {paramPairs.length > 0 && (
                    <div className="flex flex-wrap gap-1.5 text-2xs text-faint">
                      <span>方案量化参数：</span>
                      {paramPairs.map(([pk, pv]) => (
                        <span key={pk} className="mono rounded border bg-panel px-1.5 py-0.5 text-dim">
                          {pk}={typeof pv === 'number' && Math.abs(pv) <= 2 && (pk.includes('pct') || pk.includes('ratio') || pk.includes('factor') || pk.includes('risk'))
                            ? `${(pv * 100).toFixed(0)}%`
                            : String(pv)}
                        </span>
                      ))}
                    </div>
                  )}
                  {opt.trade_offs.length > 0 && (
                    <div className="text-2xs text-dim">预期利弊：{opt.trade_offs.join('；')}</div>
                  )}
                </div>
              )
            })}
          </div>
        </div>
      )}

      {/* 透明说明与可折叠数学公式 */}
      {draft.notes.length > 0 && (
        <div className="space-y-0.5 rounded border bg-bg px-3 py-2 text-2xs text-dim">
          {draft.notes.map((n, i) => (
            <div key={i}>· {n}</div>
          ))}
        </div>
      )}

      {(Object.keys(formulas).length > 0 || hardConstraints.length > 0 || contextRefs.length > 0) && (
        <details className="rounded border bg-bg px-3 py-2 text-2xs">
          <summary className="inline-flex cursor-pointer items-center gap-1.5 font-medium text-dim select-none">
            <Code2 size={12} aria-hidden /> 查看确定性计算公式、硬约束与引用清单（透明可审计）
          </summary>
          <div className="mt-2 space-y-2 border-t pt-2">
            {Object.keys(formulas).length > 0 && (
              <div className="space-y-0.5">
                <div className="font-medium text-fg">确定性计算公式：</div>
                {Object.entries(formulas).map(([k, expr]) => (
                  <div key={k} className="mono break-all text-dim">
                    {k} = {expr}
                  </div>
                ))}
              </div>
            )}
            {hardConstraints.length > 0 && (
              <div className="space-y-0.5">
                <div className="font-medium text-fg">硬约束红线：</div>
                {hardConstraints.map((c, i) => (
                  <div key={i} className="mono text-dim">· {c}</div>
                ))}
              </div>
            )}
            {contextRefs.length > 0 && (
              <div className="space-y-0.5">
                <div className="font-medium text-fg">已绑定上下文引用：</div>
                <div className="mono break-all text-dim">{contextRefs.join('、')}</div>
              </div>
            )}
          </div>
        </details>
      )}

      {/* 治理分级签认与经济学理智护栏开关 */}
      <div className="space-y-2 rounded-md border bg-bg p-3 text-2xs" data-decision-draft-governance="">
        {draft.needs_fact_confirmation && onChangeAssumptionsAttested && (
          <div className="flex flex-wrap items-start justify-between gap-2">
            <label className="flex min-w-0 flex-1 cursor-pointer items-start gap-2 text-fg">
              <input
                type="checkbox"
                className="mt-0.5 accent-[var(--accent)]"
                checked={assumptionsAttested}
                onChange={(e) => onChangeAssumptionsAttested(e.target.checked)}
                data-decision-attest-assumptions=""
              />
              <span className="leading-relaxed">
                <strong className="font-semibold">我已核对并签认以上业务参考假设</strong>
                ，允许进入正式待签批流程（未勾选时系统自动锁定为「沙盘演练态 · L1 仅参考」，禁止提交审批与写回业务系统）
              </span>
            </label>
            <span
              className="shrink-0 rounded px-2 py-0.5 font-medium"
              style={{
                color: assumptionsAttested ? 'var(--st-done)' : 'var(--st-waiting)',
                background: assumptionsAttested ? 'var(--st-done-soft)' : 'var(--st-waiting-soft)',
              }}
              data-decision-draft-tier-badge={assumptionsAttested ? 'governed' : 'sandbox'}
            >
              {assumptionsAttested ? '正式受管态（L2 可签批）' : '沙盘演练态（L1 仅参考）'}
            </span>
          </div>
        )}
        {onChangeAllowNegativeRoiSubsidy && (
          <label className="flex cursor-pointer items-start gap-2 text-dim">
            <input
              type="checkbox"
              className="mt-0.5 accent-[var(--accent)]"
              checked={allowNegativeRoiSubsidy}
              onChange={(e) => onChangeAllowNegativeRoiSubsidy(e.target.checked)}
              data-decision-allow-subsidy=""
            />
            <span className="leading-relaxed">
              允许战略补贴试算（默认开启经济学理智门禁：自动拦截净回报为负或隐含单位成本畸高的投入方案，防止亏本方案击败维持现状）
            </span>
          </label>
        )}
      </div>

      {/* 主操作栏 */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3">
        <span className="text-2xs text-dim">
          确认后由确定性引擎执行 {mcTrials.toLocaleString('zh-CN')} 次情景仿真，输出胜率、最差情景底线、经济性审计与签批建议。
        </span>
        <button
          type="button"
          className="btn btn-sm btn-primary"
          disabled={running}
          onClick={onRunConfirmed}
          data-decision-confirm-draft-run=""
        >
          {running ? <Spinner size={12} /> : <Play size={12} aria-hidden />}
          {running
            ? '后台推演执行中…'
            : draft.needs_fact_confirmation && !assumptionsAttested
              ? `沙盘演练执行 ${mcTrials.toLocaleString('zh-CN')} 次推演（L1 参考）`
              : `签认参数，执行 ${mcTrials.toLocaleString('zh-CN')} 次正式推演`}
        </button>
      </div>
    </div>
  )
}
