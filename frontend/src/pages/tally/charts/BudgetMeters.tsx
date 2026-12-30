import type { BudgetMetersProps } from './index'

const format = new Intl.NumberFormat('zh-CN')
const percentFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 })

export function BudgetMeters({ items }: BudgetMetersProps) {
  if (!items.length) return null
  return <div className="tg-kpi-grid tg-budget-meters" role="group" aria-label="执行预算用量">
    {items.map(({ label, used, limit, unit }) => {
      const bounded = limit != null && limit > 0
      const percent = bounded ? used / limit * 100 : 0
      const tone = percent >= 95 || limit === 0 ? 'danger' : percent >= 80 ? 'warn' : 'normal'
      const usage = format.format(used) + (limit != null ? ' / ' + format.format(limit) : '') + (unit ? ' ' + unit : '')
      const state = !bounded ? limit === 0 ? '额度为零' : '未设上限'
        : percent > 100 ? '已超额' : percent === 100 ? '已用尽' : percent >= 95 ? '即将用尽'
        : percent >= 80 ? '接近上限' : '已用'
      const status = state + (bounded ? ' ' + percentFormat.format(percent) + '%' : '')
      return <div key={label} className="tg-kpi-card tg-budget-meter" data-state={tone}>
        <div className="tg-kpi-label"><span>{label}</span><span>{status}</span></div>
        <div className="tg-budget-value">{usage}</div>
        {bounded && <div role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={limit}
          aria-valuenow={Math.max(0, Math.min(limit, used))} aria-valuetext={usage + '，' + status}>
          <svg width="100%" height="7" role="img" aria-label={label + '，' + status}>
            <title>{label + ' · ' + usage + ' · ' + status}</title>
            <rect width="100%" height="7" rx="3.5" fill="var(--border)" />
            <rect width={Math.max(0, Math.min(100, percent)) + '%'} height="7" rx="3.5" fill="currentColor" />
          </svg>
        </div>}
      </div>
    })}
  </div>
}
