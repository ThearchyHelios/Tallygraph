/**
 * 受管模型输入项口径绑定编辑器（Wave B2，供 ModelLibrary 使用）。
 *
 * 为每个业务事实输入项提供「绑定口径」下拉选择器（数据来自 CatalogPort.list_metrics），
 * 选中后写入 `FactDef.binding = "metric://<key>"`，让受管评估自动拉取实测值并触发新鲜度校验。
 */
import { Database } from 'lucide-react'
import type { ContextMetricItem, FactDef } from '../../api/decisions'

export function ModelFactsBindingEditor({
  facts,
  metrics,
  onChange,
}: {
  facts: FactDef[]
  metrics: ContextMetricItem[]
  onChange: (nextFacts: FactDef[]) => void
}) {
  if (!facts || facts.length === 0) return null

  const updateBinding = (idx: number, binding: string | null) => {
    const clean = binding && binding.trim() ? binding.trim() : null
    onChange(facts.map((f, i) => (i === idx ? { ...f, binding: clean } : f)))
  }

  return (
    <div className="space-y-1.5" data-model-fact-bindings="">
      <div className="flex items-center justify-between gap-2 text-2xs">
        <span className="inline-flex items-center gap-1 font-medium text-dim">
          <Database size={12} className="text-[var(--accent)]" aria-hidden />
          业务输入项与实测口径绑定（{facts.filter((f) => Boolean(f.binding)).length}/{facts.length} 已绑定）
        </span>
        <span className="text-faint">绑定后评估时自动取数并校验数据新鲜度</span>
      </div>
      <div className="space-y-1.5 rounded-md border bg-bg p-2.5">
        {facts.map((f, idx) => {
          const curBinding = f.binding ?? ''
          const isPresetMetric = metrics.some((m) => `metric://${m.key}` === curBinding)
          return (
            <div
              key={f.key}
              className="grid items-center gap-2 border-b pb-1.5 last:border-b-0 last:pb-0 sm:grid-cols-12 text-2xs"
              data-fact-binding-row={f.key}
            >
              <div className="sm:col-span-4 min-w-0">
                <div className="truncate font-medium text-fg">{f.label}</div>
                <div className="mono truncate text-faint">
                  {f.key}
                  {f.unit ? ` · ${f.unit}` : ''}
                </div>
              </div>
              <div className="sm:col-span-5">
                <select
                  className="field w-full py-1 text-2xs"
                  value={isPresetMetric ? curBinding : curBinding ? '__custom__' : ''}
                  onChange={(e) => {
                    const v = e.target.value
                    if (v === '__custom__') return
                    updateBinding(idx, v || null)
                  }}
                  aria-label={`为 ${f.label} 绑定口径`}
                  data-fact-binding-select={f.key}
                >
                  <option value="">不绑定（由评估时人工填报或问数带入）</option>
                  {metrics.map((m) => (
                    <option key={m.key} value={`metric://${m.key}`}>
                      {m.name}（{m.key}
                      {m.unit ? ` · ${m.unit}` : ''}）
                    </option>
                  ))}
                  {curBinding && !isPresetMetric && (
                    <option value="__custom__">自定义地址：{curBinding}</option>
                  )}
                </select>
              </div>
              <div className="sm:col-span-3">
                <input
                  type="text"
                  className="field mono w-full py-1 text-2xs"
                  placeholder="或手填 metric:// / sql://"
                  value={curBinding}
                  onChange={(e) => updateBinding(idx, e.target.value)}
                  aria-label={`${f.label} 自定义绑定地址`}
                />
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
