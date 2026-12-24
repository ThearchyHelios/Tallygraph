import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, Check, ChevronDown, ChevronRight, Layers, Search, ShieldAlert, X } from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type { MetricMonitoringContext, MonitoringTargetConfig } from '../../api/monitoring'

interface Props {
  metricKey: string
  scope: Record<string, unknown>
  explicitAllScope?: boolean
  monitoringTarget?: MonitoringTargetConfig
  showTargetMode?: boolean
  allowAdvancedJson?: boolean
  requireExplicitAll?: boolean
  onChange: (next: {
    scope: Record<string, unknown>
    explicitAllScope: boolean
    monitoringTarget: MonitoringTargetConfig
    scopeError: string | null
  }) => void
  onContextLoaded?: (ctx: MetricMonitoringContext) => void
}

const DEFAULT_TARGET: MonitoringTargetConfig = {
  mode: 'overall',
  split_by: [],
  include_parent_dims: true,
  new_object_policy: 'auto_include_authorized',
}

export function BusinessScopePicker({
  metricKey,
  scope,
  explicitAllScope = false,
  monitoringTarget = DEFAULT_TARGET,
  showTargetMode = true,
  allowAdvancedJson = false,
  requireExplicitAll = false,
  onChange,
  onContextLoaded,
}: Props) {
  const [ctx, setCtx] = useState<MetricMonitoringContext | null>(null)
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const [search, setSearch] = useState('')
  const [showAdvanced, setShowAdvanced] = useState(false)
  const [rawJson, setRawJson] = useState(() => JSON.stringify(scope ?? {}, null, 0))
  const [jsonError, setJsonError] = useState<string | null>(null)

  useEffect(() => {
    setRawJson(JSON.stringify(scope ?? {}, null, 0))
  }, [scope])

  const onContextLoadedRef = useRef(onContextLoaded)
  onContextLoadedRef.current = onContextLoaded

  useEffect(() => {
    setCtx(null)
    setFailed(false)
    if (!metricKey) return
    let cancelled = false
    void monitoringApi
      .getMetricContext(metricKey)
      .then((res) => {
        if (cancelled) return
        if (!res.ok || res.metric_key !== metricKey) {
          setFailed(true)
          return
        }
        setCtx(res)
        onContextLoadedRef.current?.(res)
      })
      .catch(() => {
        if (!cancelled) setFailed(true)
      })
    return () => {
      cancelled = true
    }
  }, [metricKey, retry])

  const hasScopeFilters = Object.keys(scope || {}).length > 0
  const dimList = useMemo(() => ctx?.dimensions ?? [], [ctx])

  const emit = (
    nextScope: Record<string, unknown>,
    nextExplicitAll: boolean,
    nextTarget: MonitoringTargetConfig,
    nextErr: string | null = null,
  ) => {
    setJsonError(nextErr)
    onChange({
      scope: nextScope,
      explicitAllScope: nextExplicitAll,
      monitoringTarget: nextTarget,
      scopeError: nextErr,
    })
  }

  const toggleDimValue = (dimKey: string, value: string) => {
    const next = { ...(scope || {}) }
    if (next[dimKey] === value) {
      delete next[dimKey]
    } else {
      next[dimKey] = value
    }
    const nextAll = Object.keys(next).length === 0 ? explicitAllScope : false
    emit(next, nextAll, monitoringTarget, null)
  }

  const clearAllFilters = () => {
    emit({}, true, monitoringTarget, null)
  }

  const handleModeChange = (mode: MonitoringTargetConfig['mode']) => {
    let nextSplit = [...(monitoringTarget.split_by || [])]
    if (mode !== 'overall' && nextSplit.length === 0) {
      // Pick the finest unlocked entity dimension automatically
      const unlocked = dimList.filter((d) => !(d.key in (scope || {})))
      const entDim = [...unlocked].reverse().find((d) => d.entity_key) ?? unlocked[unlocked.length - 1]
      if (entDim) nextSplit = [entDim.key]
    }
    if (mode === 'overall') {
      nextSplit = []
    }
    emit(scope, hasScopeFilters ? false : explicitAllScope || (!requireExplicitAll && mode !== 'overall'), {
      ...monitoringTarget,
      mode,
      split_by: nextSplit,
    })
  }

  const handleAdvancedJsonChange = (txt: string) => {
    setRawJson(txt)
    const trimmed = txt.trim()
    if (!trimmed) {
      emit({}, explicitAllScope, monitoringTarget, null)
      return
    }
    try {
      const parsed: unknown = JSON.parse(trimmed)
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        const msg = '高级范围必须是 JSON 对象。请用维度字段作键、对象编码作值，不支持数组或纯文本。'
        emit(scope, explicitAllScope, monitoringTarget, msg)
        return
      }
      const obj = parsed as Record<string, unknown>
      if (dimList.length > 0) {
        const validKeys = new Set(dimList.map((d) => d.key))
        const badKeys = Object.keys(obj).filter((k) => !validKeys.has(k))
        if (badKeys.length > 0) {
          const msg = `包含未知维度键：${badKeys.join(', ')}（可用：${Array.from(validKeys).join(', ')}）`
          emit(scope, explicitAllScope, monitoringTarget, msg)
          return
        }
      }
      emit(obj, Object.keys(obj).length === 0 ? explicitAllScope : false, monitoringTarget, null)
    } catch {
      emit(scope, explicitAllScope, monitoringTarget, 'JSON 格式无效，请修改后再保存。')
    }
  }

  // Estimate matched object roster & budget preview
  const preview = useMemo(() => {
    if (!ctx?.has_data || ctx.metric_key !== metricKey || jsonError || (!hasScopeFilters && !explicitAllScope)) return null
    if (monitoringTarget.mode === 'overall') {
      const lbl = hasScopeFilters
        ? Object.entries(scope)
            .map(([k, v]) => `${dimList.find((d) => d.key === k)?.label ?? k}=${String(v)}`)
            .join(' · ')
        : '整体汇总'
      return { count: 1, samples: [lbl], checksPerRun: 1 }
    }
    // Only the server knows the full approved roster. Catalog samples cannot stand in for it.
    if (monitoringTarget.new_object_policy === 'require_approval') return null
    const splitKey = monitoringTarget.split_by[0]
    if (!splitKey) return null
    const comp = ctx.composite_objects.filter((o) =>
      Object.entries(scope || {}).every(([k, v]) => !(k in o.scope) || o.scope[k] === String(v)),
    )
    if (comp.length > 0 && comp.some((o) => splitKey in o.scope)) {
      const c = comp.length
      return {
        count: c,
        samples: comp.slice(0, 8).map((o) => o.label),
        checksPerRun: monitoringTarget.mode === 'both' ? c + 1 : c,
      }
    }
    const dim = dimList.find((d) => d.key === splitKey)
    const vals = dim?.values.filter(v => !(splitKey in scope) || v.value === String(scope[splitKey])) ?? []
    const c = vals.length
    if (!c) return null
    return {
      count: c,
      samples: vals.slice(0, 8).map((v) => `${dim?.label ?? splitKey}=${v.label !== v.value ? `${v.label}(${v.value})` : v.value}`),
      checksPerRun: monitoringTarget.mode === 'both' ? c + 1 : c,
    }
  }, [ctx, metricKey, monitoringTarget, scope, hasScopeFilters, explicitAllScope, dimList, jsonError])

  if (!metricKey) return <p className="text-xs text-dim">请先选择指标再核对业务范围。</p>
  if (failed) return (
    <div role="alert" className="flex flex-wrap items-center gap-2 text-xs">
      暂时无法核对业务对象，请重试。
      <button type="button" className="btn btn-sm" onClick={() => setRetry(n => n + 1)}>重新加载业务对象</button>
    </div>
  )
  if (!ctx || ctx.metric_key !== metricKey) return <div role="status" className="text-2xs text-dim">正在从已授权业务目录加载可选对象…</div>
  const qLow = search.trim().toLowerCase()

  return (
    <div className="flex flex-col gap-3 rounded-lg border bg-elev/30 p-3 text-xs">
      {/* Step 1: Filter Scope (Which objects?) */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="font-medium text-fg">
          选择跟踪范围
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <div className="relative">
            <Search size={12} className="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 text-dim" />
            <input
              type="text"
              className="field h-7 pl-6 pr-2 text-2xs w-44"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索名称、别名或编码…"
            />
          </div>
          <button
            type="button"
            className={`rounded-md border px-2 py-1 text-2xs font-medium transition ${
              !hasScopeFilters && explicitAllScope
                ? 'border-[var(--accent)] bg-[var(--accent)]/10 text-accent'
                : 'bg-panel text-dim hover:text-fg'
            }`}
            onClick={clearAllFilters}
          >
            {!hasScopeFilters && explicitAllScope ? '✓ 全部已授权对象' : '设为全量范围'}
          </button>
        </div>
      </div>

      {!hasScopeFilters && !explicitAllScope && (
        <div
          className="flex items-center gap-2 rounded-md border px-2.5 py-1.5 text-2xs"
          style={{
            background: 'color-mix(in srgb, var(--warn) 10%, transparent)',
            borderColor: 'color-mix(in srgb, var(--warn) 35%, var(--border))',
          }}
        >
          <ShieldAlert size={13} className="shrink-0 text-[var(--warn)]" />
          <span className="text-fg">
            请选择要跟踪的对象。若要跟踪全部已授权对象，请选「设为全量范围」。
          </span>
        </div>
      )}

      {!ctx.has_data && (
        <div className="rounded-md border border-dashed bg-panel px-3 py-2 text-2xs text-dim">
          {ctx.empty_hint ?? '当前指标暂无可用历史数据。'}
        </div>
      )}

      {dimList.length > 0 && (
        <div className="flex flex-col gap-2">
          {dimList.map((dim) => {
            const filteredVals = dim.values.filter((v) => {
              if (!qLow) return true
              return `${v.value} ${v.label} ${v.aliases.join(' ')}`.toLowerCase().includes(qLow)
            })
            const selected = scope?.[dim.key]
            return (
              <div key={dim.key} className="flex flex-col gap-1">
                <div className="flex items-center gap-2 text-2xs text-dim">
                  <span className="font-medium text-fg">{dim.label}</span>
                  <span>({dim.value_count} 项)</span>
                  {selected ? (
                    <button
                      type="button"
                      className="inline-flex items-center gap-0.5 text-accent hover:underline"
                      onClick={() => toggleDimValue(dim.key, String(selected))}
                    >
                      <X size={11} /> 清除已选
                    </button>
                  ) : null}
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {filteredVals.slice(0, 24).map((v) => {
                    const active = String(selected ?? '') === v.value
                    const showLabel = v.label && v.label !== v.value ? `${v.label} (${v.value})` : v.value
                    return (
                      <button
                        key={v.value}
                        type="button"
                        onClick={() => toggleDimValue(dim.key, v.value)}
                        className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-2xs transition ${
                          active
                            ? 'border-[var(--accent)] bg-[var(--accent)] text-white font-medium'
                            : 'bg-panel text-fg hover:border-[var(--accent)]'
                        }`}
                      >
                        {active && <Check size={10} />}
                        {showLabel}
                      </button>
                    )
                  })}
                  {filteredVals.length === 0 && (
                    <span className="text-2xs text-faint">无匹配对象</span>
                  )}
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* Step 2: Monitoring Granularity (Overall vs Per-Object vs Both) */}
      {showTargetMode && (
        <div className="mt-1 flex flex-col gap-2 border-t pt-2.5">
          <div className="flex items-center gap-1.5 font-medium text-fg">
            <Layers size={13} className="text-accent" />
            如何判断异常？
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            {(
              [
                {
                  id: 'per_object',
                  title: '逐个检查',
                  desc: '每个对象单独判断，分别计算连续异常期数',
                },
                {
                  id: 'overall',
                  title: '只看整体',
                  desc: '汇总所选范围的数据，只判断整体是否异常',
                },
                {
                  id: 'both',
                  title: '两者都看',
                  desc: '即使整体正常，也能看到个别对象的异常',
                },
              ] as const
            ).map((opt) => {
              const active = monitoringTarget.mode === opt.id
              return (
                <button
                  key={opt.id}
                  type="button"
                  aria-pressed={active}
                  onClick={() => handleModeChange(opt.id)}
                  className={`flex flex-col gap-0.5 rounded-lg border p-2 text-left transition ${
                    active ? 'border-[var(--accent)] bg-[var(--accent)]/10' : 'bg-panel hover:border-[var(--accent)]/50'
                  }`}
                >
                  <span className={`font-semibold ${active ? 'text-accent' : 'text-fg'}`}>{opt.title}</span>
                  <span className="text-[11px] leading-snug text-dim">{opt.desc}</span>
                </button>
              )
            })}
          </div>

          {monitoringTarget.mode !== 'overall' && (
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div>
                <label className="mb-1 block text-2xs text-dim">按哪类对象逐个检查</label>
                <select
                  className="field h-8 text-xs"
                  aria-label="按哪类对象逐个检查"
                  value={monitoringTarget.split_by[0] ?? ''}
                  onChange={(e) =>
                    emit(scope, explicitAllScope, {
                      ...monitoringTarget,
                      split_by: e.target.value ? [e.target.value] : [],
                    })
                  }
                >
                  <option value="">请选择对象维度…</option>
                  {dimList
                    .filter((d) => !(d.key in (scope || {})))
                    .map((d) => (
                      <option key={d.key} value={d.key}>
                        {d.label}（{d.value_count} 个已授权对象）
                      </option>
                    ))}
                </select>
              </div>
              <div>
                <label className="mb-1 block text-2xs text-dim">后续新增对象纳入策略</label>
                <select
                  className="field h-8 text-xs"
                  aria-label="如何处理新增对象"
                  value={monitoringTarget.new_object_policy ?? 'auto_include_authorized'}
                  onChange={(e) =>
                    emit(scope, explicitAllScope, {
                      ...monitoringTarget,
                      new_object_policy: e.target.value as MonitoringTargetConfig['new_object_policy'],
                    })
                  }
                >
                  <option value="auto_include_authorized">自动纳入已授权新增对象（初期标为历史不足）</option>
                  <option value="require_approval">核对名单后才纳入新对象</option>
                </select>
              </div>
            </div>
          )}

          {/* Live Roster & Budget Preview */}
          {preview && <div className="rounded-md border bg-panel px-3 py-2 text-2xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-medium text-fg">
                预计覆盖 <strong className="tnum text-accent">{preview.count}</strong> 个对象，每次检查{' '}
                <strong className="tnum">{preview.checksPerRun}</strong> 项。实际名单请在保存前预览。
              </span>
            </div>
            {preview.samples.length > 0 && (
              <div className="mt-1 flex flex-wrap gap-1">
                {preview.samples.map((s) => (
                  <span key={s} className="rounded border bg-elev px-1.5 py-0.5 text-[11px] text-dim">
                    {s}
                  </span>
                ))}
                {preview.count > preview.samples.length && (
                  <span className="text-[11px] text-faint">…等共 {preview.count} 项</span>
                )}
              </div>
            )}
          </div>}
        </div>
      )}

      {/* Optional Builder-Only Advanced JSON Editor */}
      {allowAdvancedJson && (
        <div className="border-t pt-2">
          <button
            type="button"
            className="inline-flex items-center gap-1 text-2xs text-dim hover:text-fg"
            onClick={() => setShowAdvanced((v) => !v)}
          >
            {showAdvanced ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
            高级范围设置
          </button>
          {showAdvanced && (
            <div className="mt-1.5 flex flex-col gap-1">
              <input
                className="field mono text-2xs"
                value={rawJson}
                onChange={(e) => handleAdvancedJsonChange(e.target.value)}
                placeholder="{}"
              />
              {jsonError && (
                <div className="inline-flex items-center gap-1 text-2xs text-[var(--err)]">
                  <AlertTriangle size={12} />
                  {jsonError}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
