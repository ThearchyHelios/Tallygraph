import type { BudgetMetersProps } from './index'

export function BudgetMeters({ items }: BudgetMetersProps) {
  return (
    <div className="tg-kpi-grid" role="group" aria-label="执行预算用量">
      {items.map(item => (
        <div key={item.label} className="tg-kpi-card">
          <div className="tg-kpi-label">{item.label}</div>
          <div className="tg-kpi-value">
            {item.used.toLocaleString('zh-CN')}
            {item.limit != null && <small> / {item.limit.toLocaleString('zh-CN')}</small>}
            {item.unit && <small> {item.unit}</small>}
          </div>
        </div>
      ))}
    </div>
  )
}
