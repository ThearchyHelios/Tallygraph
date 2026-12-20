/**
 * 构建者将工作表升级为受管决策模型草稿的表单抽屉（供 WorksheetView 使用）。
 */
import { ArrowUpRight } from 'lucide-react'
import type { ContextMetricItem, WorksheetParameter } from '../../api/decisions'
import { Spinner } from '../../components/ui'

export function WorksheetPromoteDrawer({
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
  return (
    <section
      className="rounded-lg border border-[var(--accent)] bg-panel p-4 space-y-3"
      data-promote-drawer=""
    >
      <div className="flex items-center justify-between">
        <div className="text-xs font-semibold text-fg">将当前推演工作表升级为受管决策模型草稿</div>
        <button type="button" className="btn btn-xs btn-ghost" onClick={onCancel}>
          取消
        </button>
      </div>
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
            />
          </label>
          <label className="space-y-1 text-2xs">
            <span className="font-medium text-dim">默认审批角色</span>
            <input
              type="text"
              className="field w-full text-xs"
              value={approver}
              onChange={(e) => onApproverChange(e.target.value)}
            />
          </label>
        </div>

        {catalogMetrics.length > 0 && (
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-dim">可选：将参数绑定到受管语义指标（metric://）</div>
            <div className="grid gap-2 sm:grid-cols-2">
              {parameters.map((p) => (
                <label key={p.key} className="flex items-center justify-between gap-2 rounded border bg-bg px-2 py-1.5 text-2xs">
                  <span className="truncate font-medium text-fg">{p.label}</span>
                  <select
                    className="field w-48 py-0.5 text-2xs"
                    value={bindings[p.key] ?? ''}
                    onChange={(e) => onBindingChange(p.key, e.target.value)}
                  >
                    <option value="">暂不绑定（评估时手工填）</option>
                    {catalogMetrics.map((m) => (
                      <option key={m.key} value={`metric://${m.key}`}>
                        {m.name}（{m.key}）
                      </option>
                    ))}
                  </select>
                </label>
              ))}
            </div>
          </div>
        )}

        <label className="block space-y-1 text-2xs">
          <span className="font-medium text-dim">硬约束表达式（每行一条，例如 line_utilization &lt;= 1.0）</span>
          <textarea
            rows={2}
            className="field mono w-full text-xs"
            value={constraints}
            onChange={(e) => onConstraintsChange(e.target.value)}
            placeholder="line_utilization <= 1.0"
          />
        </label>

        <div className="flex justify-end gap-2">
          <button type="button" className="btn btn-xs btn-ghost" onClick={onCancel}>
            取消
          </button>
          <button type="submit" className="btn btn-xs btn-primary" disabled={promoting} data-promote-submit="">
            {promoting ? <Spinner size={11} /> : <ArrowUpRight size={11} aria-hidden />}
            创建受管模型草稿并前往模型库
          </button>
        </div>
      </form>
    </section>
  )
}
