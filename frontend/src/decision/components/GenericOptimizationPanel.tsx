/**
 * 通用约束优化建模与确定性求解面板（Wave F1：LP/MILP + 对偶影子价格，默认 L1 仅供参考）。
 */
import { useState } from 'react'
import { AlertTriangle, CheckCircle2, Play, Rocket, Sliders, X } from 'lucide-react'
import { api } from '../../api/client'
import type { OptimizationDraft, OptimizationPayload } from '../../api/decisions'
import { Spinner, toast } from '../../components/ui'

export function GenericOptimizationPanel({
  payload,
  isBuilder,
  onUpdate,
  onPromoted,
  onClose,
}: {
  payload: OptimizationPayload
  isBuilder: boolean
  onUpdate: (next: OptimizationPayload) => void
  onPromoted?: (modelId: string) => void
  onClose: () => void
}) {
  const [draft, setDraft] = useState<OptimizationDraft>(payload.draft)
  const [solving, setSolving] = useState(false)
  const [promoting, setPromoting] = useState(false)

  const sol = payload.solution
  const isOptimal = sol.status === 'OPTIMAL'

  const updateConstraintRhs = (idx: number, raw: string) => {
    const val = Number(raw)
    if (!Number.isFinite(val)) return
    setDraft((prev) => ({
      ...prev,
      confirmed: true,
      constraints: prev.constraints.map((c, i) => (i === idx ? { ...c, rhs: val } : c)),
    }))
  }

  const updateVarBound = (idx: number, field: 'low' | 'high', raw: string) => {
    setDraft((prev) => ({
      ...prev,
      confirmed: true,
      variables: prev.variables.map((v, i) => {
        if (i !== idx) return v
        if (field === 'high' && raw.trim() === '') return { ...v, high: null }
        const n = Number(raw)
        if (!Number.isFinite(n)) return v
        return { ...v, [field]: n }
      }),
    }))
  }

  const handleResolve = async () => {
    setSolving(true)
    try {
      const confirmedDraft: OptimizationDraft = { ...draft, confirmed: true }
      const next = await api.decisions.solveOptimization(confirmedDraft)
      setDraft(next.draft)
      onUpdate(next)
      toast.ok('已完成确定性 LP/MILP 重算')
    } catch (err) {
      toast.error(err)
    } finally {
      setSolving(false)
    }
  }

  const handlePromote = async () => {
    setPromoting(true)
    try {
      const res = await api.decisions.promoteOptimization({
        draft: { ...draft, confirmed: true },
      })
      toast.ok(`已将优化方案保存为受管模型草稿「${res.model.title}」`)
      onPromoted?.(res.model.model_id)
    } catch (err) {
      toast.error(err)
    } finally {
      setPromoting(false)
    }
  }

  return (
    <section
      className="rounded-lg border border-[var(--accent)] bg-panel p-4 space-y-3"
      data-generic-optimization-panel=""
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b pb-2.5">
        <div className="space-y-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <Sliders size={14} className="text-[var(--accent)]" aria-hidden />
            <span className="text-sm font-semibold text-fg">{draft.title || '通用约束优化模型（LP/MILP）'}</span>
            <span className="chip">仅供参考（L1）</span>
            <span className="chip">{sol.has_integers ? '混合整数规划' : '线性规划'}</span>
          </div>
          <p className="text-2xs text-dim">{sol.summary}</p>
        </div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={solving}
            onClick={() => void handleResolve()}
            data-opt-resolve=""
          >
            {solving ? <Spinner size={11} /> : <Play size={11} aria-hidden />} 确认约束并重新求解
          </button>
          {isBuilder && isOptimal && (
            <button
              type="button"
              className="btn btn-xs"
              disabled={promoting}
              onClick={() => void handlePromote()}
              data-opt-promote=""
            >
              {promoting ? <Spinner size={11} /> : <Rocket size={11} aria-hidden />} 升级为受管模型草稿
            </button>
          )}
          <button type="button" className="btn btn-xs btn-ghost" aria-label="关闭优化面板" onClick={onClose}>
            <X size={13} />
          </button>
        </div>
      </div>

      {/* AI 起草声明与仅供参考护栏 */}
      <div
        className="flex items-start gap-2 rounded-md border px-3 py-2 text-2xs"
        style={{
          borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
          background: 'var(--st-waiting-soft)',
        }}
        data-opt-disclaimer=""
      >
        <AlertTriangle size={13} className="mt-0.5 shrink-0 text-[var(--st-waiting)]" aria-hidden />
        <div className="space-y-0.5 text-fg">
          <div className="font-semibold">{sol.disclaimer}</div>
          <div className="text-dim">
            变量与约束支持在下方直接调整，调整后点击「确认约束并重新求解」由确定性运筹求解器实时重算；所有数值绝不由语言模型心算。
          </div>
        </div>
      </div>

      {/* 最优目标汇总 */}
      <div className="grid gap-2 sm:grid-cols-3">
        <div className="rounded-md border bg-bg p-2.5 text-2xs">
          <div className="text-faint">求解状态</div>
          <div className="mt-0.5 flex items-center gap-1 text-xs font-semibold text-fg" data-opt-status={sol.status}>
            {isOptimal ? (
              <CheckCircle2 size={13} className="text-[var(--st-done)]" aria-hidden />
            ) : (
              <AlertTriangle size={13} className="text-[var(--st-failed)]" aria-hidden />
            )}
            <span>
              {sol.status === 'OPTIMAL'
                ? '已求得最优解'
                : sol.status === 'INFEASIBLE'
                  ? '无可行解（约束冲突）'
                  : sol.status === 'UNBOUNDED'
                    ? '目标无界（缺上限约束）'
                    : '求解未收敛'}
            </span>
          </div>
        </div>
        <div className="rounded-md border bg-bg p-2.5 text-2xs">
          <div className="text-faint">
            {sol.direction === 'maximize' ? '最大化目标' : '最小化目标'} · {sol.objective_label}
          </div>
          <div className="tnum mt-0.5 text-sm font-semibold text-[var(--accent)]" data-opt-objective-value="">
            {sol.objective_value != null
              ? `${sol.objective_value.toLocaleString('zh-CN', { maximumFractionDigits: 4 })} ${sol.objective_unit || ''}`
              : '—'}
          </div>
        </div>
        <div className="rounded-md border bg-bg p-2.5 text-2xs">
          <div className="text-faint">模型规模与耗时</div>
          <div className="tnum mt-0.5 text-xs font-medium text-fg">
            {draft.variables.length} 个变量 · {draft.constraints.length} 条约束 · {sol.elapsed_ms ?? 0} 毫秒
          </div>
        </div>
      </div>

      {/* 决策变量最优分配表 */}
      <div className="space-y-1.5">
        <div className="text-2xs font-medium text-dim">决策变量最优分配（可直接微调上下限）</div>
        <div className="overflow-x-auto rounded border bg-bg text-2xs">
          <table className="w-full text-left">
            <thead className="border-b bg-elev text-dim">
              <tr>
                <th className="px-2.5 py-1.5">决策变量</th>
                <th className="px-2.5 py-1.5 text-right">最优解</th>
                <th className="px-2.5 py-1.5 text-right">下限</th>
                <th className="px-2.5 py-1.5 text-right">上限</th>
                <th className="px-2.5 py-1.5">类型</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {draft.variables.map((v, idx) => {
                const val = sol.values?.[v.key]
                return (
                  <tr key={v.key} data-opt-var-row={v.key}>
                    <td className="px-2.5 py-1.5 font-medium text-fg">
                      {v.label}
                      {v.unit ? <span className="ml-1 text-faint">（{v.unit}）</span> : null}
                    </td>
                    <td className="tnum px-2.5 py-1.5 text-right font-semibold text-[var(--accent)]">
                      {val != null ? val.toLocaleString('zh-CN', { maximumFractionDigits: 4 }) : '—'}
                    </td>
                    <td className="px-2.5 py-1 text-right">
                      <input
                        type="number"
                        step="any"
                        className="field tnum w-20 py-0.5 text-right text-2xs"
                        value={v.low}
                        onChange={(e) => updateVarBound(idx, 'low', e.target.value)}
                      />
                    </td>
                    <td className="px-2.5 py-1 text-right">
                      <input
                        type="number"
                        step="any"
                        className="field tnum w-20 py-0.5 text-right text-2xs"
                        placeholder="无上限"
                        value={v.high ?? ''}
                        onChange={(e) => updateVarBound(idx, 'high', e.target.value)}
                      />
                    </td>
                    <td className="px-2.5 py-1.5 text-dim">{v.is_integer ? '整数' : '连续'}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* 约束紧弛状态与对偶影子价格 */}
      {sol.shadow_prices.length > 0 && (
        <div className="space-y-1.5">
          <div className="text-2xs font-medium text-dim">
            瓶颈约束与影子价格（放宽 1 单位约束对目标的边际改善）
          </div>
          <div className="overflow-x-auto rounded border bg-bg text-2xs">
            <table className="w-full text-left">
              <thead className="border-b bg-elev text-dim">
                <tr>
                  <th className="px-2.5 py-1.5">约束条件</th>
                  <th className="px-2.5 py-1.5 text-right">当前占用</th>
                  <th className="px-2.5 py-1.5 text-right">上限 / 要求</th>
                  <th className="px-2.5 py-1.5">状态</th>
                  <th className="px-2.5 py-1.5">影子价格与业务解读</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {draft.constraints.map((c, idx) => {
                  const sp = sol.shadow_prices.find((s) => s.constraint_key === c.key)
                  return (
                    <tr key={c.key} data-opt-constraint-row={c.key}>
                      <td className="px-2.5 py-1.5 font-medium text-fg">
                        {c.label}
                        {c.unit ? <span className="ml-1 text-faint">（{c.unit}）</span> : null}
                      </td>
                      <td className="tnum px-2.5 py-1.5 text-right text-dim">
                        {sp ? sp.lhs_value.toLocaleString('zh-CN', { maximumFractionDigits: 4 }) : '—'}
                      </td>
                      <td className="px-2.5 py-1 text-right">
                        <span className="mr-1 text-faint">{c.sense}</span>
                        <input
                          type="number"
                          step="any"
                          className="field tnum w-24 py-0.5 text-right text-2xs"
                          value={c.rhs}
                          onChange={(e) => updateConstraintRhs(idx, e.target.value)}
                          data-opt-rhs={c.key}
                        />
                      </td>
                      <td className="px-2.5 py-1.5">
                        {sp?.binding ? (
                          <span
                            className="rounded px-1.5 py-0.5 font-medium"
                            style={{ color: 'var(--st-waiting)', background: 'var(--st-waiting-soft)' }}
                          >
                            瓶颈已满
                          </span>
                        ) : (
                          <span className="text-faint">有余量</span>
                        )}
                      </td>
                      <td className="px-2.5 py-1.5 text-dim">{sp?.interpretation || '—'}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {draft.assumptions && draft.assumptions.length > 0 && (
        <div className="rounded border bg-bg px-3 py-2 text-2xs text-dim space-y-0.5">
          <div className="font-medium text-fg">起草前提假设（请业务核对）</div>
          {draft.assumptions.map((a, i) => (
            <div key={i}>· {a}</div>
          ))}
        </div>
      )}
    </section>
  )
}
