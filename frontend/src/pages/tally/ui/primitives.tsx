import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { Check, FileCheck2, Search, X } from 'lucide-react'
import { offset, type Period } from '../api'

export type Tone = 'neutral' | 'positive' | 'negative' | 'warn' | 'accent'
export type PillTone = 'neutral' | 'good' | 'caution' | 'danger' | 'accent'

export function KpiCard({
  label, value, meta, tone = 'neutral', icon, title,
}: {
  label: string
  value: ReactNode
  meta?: ReactNode
  tone?: Tone
  icon?: ReactNode
  title?: string
}) {
  return (
    <div className="tg-kpi-card" data-tone={tone} title={title}>
      <div className="tg-kpi-label">
        <span>{label}</span>
        {icon}
      </div>
      <div className="tg-kpi-value">{value}</div>
      {meta != null && <div className="tg-kpi-meta">{meta}</div>}
    </div>
  )
}

export function KpiStrip({ children, label = '核心指标概览' }: { children: ReactNode; label?: string }) {
  return (
    <div className="tg-kpi-grid" role="group" aria-label={label}>
      {children}
    </div>
  )
}

export function StatusPill({
  tone = 'neutral', icon, title, children,
}: {
  tone?: PillTone
  icon?: ReactNode
  title?: string
  children: ReactNode
}) {
  return (
    <span className="tg-status-pill" data-tone={tone} title={title}>
      {icon}
      {children}
    </span>
  )
}

export function SectionCard({
  title, subtitle, icon, badge, actions, tone, className, label, children,
}: {
  title?: ReactNode
  subtitle?: ReactNode
  icon?: ReactNode
  badge?: ReactNode
  actions?: ReactNode
  tone?: 'accent' | 'warn' | 'danger' | 'good'
  className?: string
  label?: string
  children: ReactNode
}) {
  return (
    <section
      className={className ? `tg-section-card ${className}` : 'tg-section-card'}
      data-tone={tone}
      aria-label={label}
    >
      {(title || badge || actions) && (
        <div className="tg-section-head">
          <div className="tg-section-title-group">
            {title && (
              <h2 className="tg-section-title">
                {icon}
                <span>{title}</span>
                {badge}
              </h2>
            )}
            {subtitle && <p className="tg-section-sub">{subtitle}</p>}
          </div>
          {actions && <div className="tg-section-actions">{actions}</div>}
        </div>
      )}
      {children}
    </section>
  )
}

export type StepItem = {
  id: string
  label: string
  detail?: string
  state: 'done' | 'current' | 'upcoming' | 'warn'
}

export function LifecycleStepper({ steps, label = '流程进度' }: { steps: StepItem[]; label?: string }) {
  return (
    <ol className="tg-stepper" aria-label={label}>
      {steps.map((step, i) => (
        <li
          key={step.id}
          className="tg-step"
          data-state={step.state}
          aria-current={step.state === 'current' ? 'step' : undefined}
        >
          <span className="tg-step-num" aria-hidden="true">
            {step.state === 'done' ? <Check size={12} /> : i + 1}
          </span>
          <div className="tg-step-body">
            <span className="tg-step-label">{step.label}</span>
            {step.detail && <span className="tg-step-detail">{step.detail}</span>}
          </div>
        </li>
      ))}
    </ol>
  )
}

/**
 * Native <dialog> slide-over drawer following Modern Web Guidance:
 * - Uses showModal() for native top-layer, Esc dismissal, and focus return.
 * - Uses closedby="any" with a pointer-bounds fallback for Safari light-dismiss.
 * - Safe in SSR (renderToStaticMarkup) where <dialog> renders closed until triggered.
 */
export function AuditDrawer({
  title, subtitle, triggerLabel = '查看原件与审计证据', triggerIcon, children,
}: {
  title: string
  subtitle?: string
  triggerLabel?: string
  triggerIcon?: ReactNode
  children: ReactNode
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const [open, setOpen] = useState(false)
  const titleId = useId()

  useEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    if (open) {
      if (!dialog.open && typeof dialog.showModal === 'function') dialog.showModal()
    } else if (dialog.open) {
      dialog.close()
    }
  }, [open])

  useEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    const onClose = () => {
      dialog.returnValue = ''
      setOpen(false)
    }
    dialog.addEventListener('close', onClose)
    // Light-dismiss fallback when native closedBy is unavailable (e.g. Safari)
    let cleanupLightDismiss: (() => void) | undefined
    if (typeof HTMLDialogElement !== 'undefined' && !('closedBy' in HTMLDialogElement.prototype)) {
      let pressedOutside = false
      const outside = (e: PointerEvent) => {
        const r = dialog.getBoundingClientRect()
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom
      }
      const onDown = (e: PointerEvent) => { pressedOutside = outside(e) }
      const onUp = (e: PointerEvent) => { if (pressedOutside && outside(e)) dialog.close() }
      dialog.addEventListener('pointerdown', onDown)
      dialog.addEventListener('pointerup', onUp)
      cleanupLightDismiss = () => {
        dialog.removeEventListener('pointerdown', onDown)
        dialog.removeEventListener('pointerup', onUp)
      }
    }
    return () => {
      dialog.removeEventListener('close', onClose)
      cleanupLightDismiss?.()
    }
  }, [])

  return (
    <>
      <button
        type="button"
        className="btn btn-xs btn-ghost"
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(true)}
      >
        {triggerIcon ?? <FileCheck2 size={14} aria-hidden />}
        {triggerLabel}
      </button>
      <dialog
        ref={ref}
        className="tg-drawer"
        aria-labelledby={titleId}
        {...({ closedby: 'any' } as Record<string, string>)}
      >
        <div className="tg-drawer-head">
          <div>
            <h1 id={titleId}>{title}</h1>
            {subtitle && <p className="tg-meta">{subtitle}</p>}
          </div>
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            aria-label="关闭审计抽屉"
            onClick={() => setOpen(false)}
          >
            <X size={15} aria-hidden /> 关闭
          </button>
        </div>
        <div className="tg-drawer-body tg-stack">
          {open && children}
        </div>
      </dialog>
    </>
  )
}

export function FilterBar({
  query, onQuery, placeholder = '搜索…', options, active, onSelect, countText,
}: {
  query: string
  onQuery: (value: string) => void
  placeholder?: string
  options?: { id: string; label: string }[]
  active?: string
  onSelect?: (id: string) => void
  countText?: string
}) {
  return (
    <div className="tg-filter-bar" role="search">
      <label className="tg-filter-search">
        <Search size={14} aria-hidden />
        <input
          type="search"
          className="field"
          value={query}
          placeholder={placeholder}
          aria-label={placeholder}
          onChange={e => onQuery(e.target.value)}
        />
      </label>
      {options && options.length > 0 && onSelect && (
        <div className="tg-filter-chips" role="group" aria-label="筛选分类">
          {options.map(opt => (
            <button
              key={opt.id}
              type="button"
              className="tg-chip"
              aria-pressed={active === opt.id}
              onClick={() => onSelect(opt.id)}
            >
              {opt.label}
            </button>
          ))}
        </div>
      )}
      {countText && <span className="tg-filter-count">{countText}</span>}
    </div>
  )
}

export function EmptyState({
  icon, title, description, action,
}: {
  icon: ReactNode
  title: string
  description?: string
  action?: ReactNode
}) {
  return (
    <div className="tg-empty" role="status">
      <div className="tg-empty-icon" aria-hidden="true">{icon}</div>
      <h3>{title}</h3>
      {description && <p>{description}</p>}
      {action}
    </div>
  )
}

export function DateRangePresets({
  anchorEnd, onSelect,
}: {
  anchorEnd: string
  onSelect: (period: Period) => void
}) {
  if (!anchorEnd) return null
  const presets: { label: string; days: number }[] = [
    { label: '单日', days: 1 },
    { label: '近 7 天', days: 7 },
    { label: '近 14 天', days: 14 },
    { label: '近 30 天', days: 30 },
  ]
  return (
    <div className="tg-presets" role="group" aria-label="快捷期间">
      {presets.map(p => (
        <button
          key={p.days}
          type="button"
          onClick={() => onSelect({ start: offset(anchorEnd, -p.days), end: anchorEnd })}
        >
          {p.label}
        </button>
      ))}
    </div>
  )
}
