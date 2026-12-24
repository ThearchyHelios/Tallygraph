import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { AlertTriangle, ArrowLeft, GitCompare, Play, ShieldCheck } from 'lucide-react'
import { monitoringApi } from '../../api/monitoring'
import type { MonitoringWatch, MonitoringWatchVersion, WatchReplayResult } from '../../api/monitoring'
import { comparisonThreshold, periodLabel } from './metricRules'
import { Spinner, toast } from '../../components/ui'
import { MonitoringLayout } from './MonitoringLayout'
import { GateBadge, TrendComparisonChart, TrustBadge, WatchStateBadge } from './MonitoringCharts'

export function MonitoringReplayPage() {
  const { watchId } = useParams<{ watchId: string }>()
  const [searchParams] = useSearchParams()
  const initVer = searchParams.get('version') ? Number(searchParams.get('version')) : null
  return <WatchReplay key={`${watchId}-${initVer}`} watchId={watchId} initVer={initVer} />
}

function ReplayChanges({ result }: { result: WatchReplayResult }) {
  const changes = result.changes
  if (!changes) return null
  return (
    <div data-testid="paired-changes" className="mt-3 space-y-2 rounded-lg bg-elev/50 p-3 text-xs">
      <p className="font-medium">两套规则使用同一批数据 · 可比 {changes.comparable} 次 · 触发情况不变 {changes.unchanged} 次</p>
      {([['新增提醒', changes.added], ['减少提醒', changes.removed], ['无法比较', changes.excluded]] as const)
        .map(([title, rows]) => rows.length > 0 ? (
          <details key={title}>
            <summary className="cursor-pointer">{title} {rows.length} 次 · {rows[0].period} {rows[0].subject}{rows.length > 1 ? ' 等' : ''}</summary>
            <ul className="mt-2 max-h-52 overflow-y-auto">
              {rows.map((row, index) => (
                <li key={index} className="flex flex-wrap items-center gap-2 py-1">
                  {row.period} · {row.subject} <GateBadge status={row.before} /> → <GateBadge status={row.after} />
                </li>
              ))}
            </ul>
          </details>
        ) : <p key={title}>{title} 0 次</p>)}
      <p className="text-dim">缺数、基准不足或质量阻断的记录不计入增减。未经人工标记，不能判断误报和漏报。</p>
    </div>
  )
}

function WatchReplay({ watchId, initVer }: { watchId?: string; initVer: number | null }) {
  const [watch, setWatch] = useState<MonitoringWatch | null>(null)
  const [versions, setVersions] = useState<MonitoringWatchVersion[]>([])
  const [unit, setUnit] = useState('')
  const [grain, setGrain] = useState('')
  const autoRan = useRef(false)
  const [version, setVersion] = useState<number | null>(initVer)
  const [startPeriod, setStartPeriod] = useState('')
  const [endPeriod, setEndPeriod] = useState('')
  const [hasData, setHasData] = useState<boolean | null>(null)
  const [emptyHint, setEmptyHint] = useState<string | null>(null)
  const [fastPreview, setFastPreview] = useState(false)
  const [selectedSubjectHash, setSelectedSubjectHash] = useState<string>('__primary__')

  // Primary replay result
  const [replay, setReplay] = useState<WatchReplayResult | null>(null)
  const [running, setRunning] = useState(false)

  // What-If Rule B comparison state
  const [previous, setPrevious] = useState<WatchReplayResult | null>(null)
  const [compareDrop, setCompareDrop] = useState<number | ''>(5.0)
  const [compareConsec, setCompareConsec] = useState<number | ''>(1)
  const [compareReplay, setCompareReplay] = useState<WatchReplayResult | null>(null)
  const [comparing, setComparing] = useState(false)
  const config = versions.find(v => v.version === version)
  const periodHint = periodLabel(config?.grain || grain)
  const comparison = config && !['between', 'outside'].includes(String(config.rule.op)) &&
    comparisonThreshold(config, unit || replay?.daily_details[0]?.unit || '', Number(compareDrop))
  const canCompare = !!comparison && Number.isFinite(compareDrop) && (config?.baseline.kind === 'fixed_threshold' || Number(compareDrop) > 0)
    && Number.isInteger(compareConsec) && Number(compareConsec) >= 1 && Number(compareConsec) <= 14

  const loadWatch = useCallback(async () => {
    if (!watchId) return
    try {
      const [w, ctx, history] = await Promise.all([
        monitoringApi.getWatch(watchId),
        monitoringApi.getWatchContext(watchId).catch(() => null),
        monitoringApi.listWatchVersions(watchId).catch(() => null),
      ])
      setWatch(w)
      setVersions(history?.items ?? [w.active_version_detail, w.latest_version_detail].filter((v): v is MonitoringWatchVersion => !!v))
      const v = initVer ?? w.latest_version
      if (v) setVersion(v)
      if (ctx) {
        setGrain(ctx.default_time_grain)
        setUnit(ctx.unit)
        setHasData(ctx.has_data)
        setEmptyHint(ctx.empty_hint)
        if (ctx.date_range.suggested_replay_start) setStartPeriod(ctx.date_range.suggested_replay_start)
        if (ctx.date_range.suggested_replay_end) setEndPeriod(ctx.date_range.suggested_replay_end)
      }
    } catch (e) {
      toast.error(e)
    }
  }, [watchId, initVer])

  useEffect(() => {
    void loadWatch()
  }, [loadWatch])

  const runPrimary = useCallback(async () => {
    if (!watchId || !config || !startPeriod || !endPeriod) return
    setReplay(null)
    setPrevious(null)
    setCompareReplay(null)
    setRunning(true)
    try {
      const res = await monitoringApi.replayWatch(watchId, {
        version,
        start_period: startPeriod,
        end_period: endPeriod,
        run_reconciliation: !fastPreview,
        fast_preview: fastPreview,
      })
      if (res.version !== version) throw new Error('回放版本不一致，请重新核对。')
      setReplay(res)
      setSelectedSubjectHash('__primary__')
    } catch (e) {
      toast.error(e)
    } finally {
      setRunning(false)
    }
  }, [watchId, version, config, startPeriod, endPeriod, fastPreview])

  useEffect(() => {
    if (watch && version && startPeriod && endPeriod && !autoRan.current) {
      autoRan.current = true
      void runPrimary()
    }
  }, [watch, version, startPeriod, endPeriod, runPrimary])

  const invalidate = () => {
    autoRan.current = true
    setReplay(null)
    setPrevious(null)
    setCompareReplay(null)
  }

  const active = watch?.active_version_detail
  const comparable = active && config && active.grain === config.grain && active.metric_key === config.metric_key &&
    active.definition_hash === config.definition_hash && active.scope_hash === config.scope_hash
  const runPrevious = async () => {
    if (!watchId || !comparable || !active || !replay || comparing) return
    setComparing(true)
    setPrevious(null)
    setCompareReplay(null)
    try {
      const original = await monitoringApi.replayWatch(watchId, {
        version: active.version, compare_version: version, expected_active_version: active.version,
        start_period: replay.start_period, end_period: replay.end_period,
        run_reconciliation: !fastPreview, fast_preview: fastPreview,
      })
      if (!original.companion || original.version !== active.version || original.companion.version !== version) throw new Error('版本已变化，请重新回放。')
      setReplay(original.companion)
      setSelectedSubjectHash('__primary__')
      setPrevious(original)
    } catch (e) {
      toast.error(e)
    } finally {
      setComparing(false)
    }
  }

  const runCompare = async () => {
    if (!watchId || !canCompare || !comparison || !replay || comparing) return
    setComparing(true)
    setPrevious(null)
    setCompareReplay(null)
    try {
      const res = await monitoringApi.replayWatch(watchId, {
        version,
        start_period: startPeriod,
        end_period: endPeriod,
        run_reconciliation: !fastPreview,
        fast_preview: fastPreview,
        compare_version: version,
        override_rule: {
          ...comparison.rule,
          consecutive: Number(compareConsec),
        },
      })
      if (!res.companion || res.companion.version !== version || res.version !== version) throw new Error('无法核对原规则，请重新回放。')
      setReplay(res.companion)
      setSelectedSubjectHash('__primary__')
      setCompareReplay(res)
      toast.ok('对比规则回放已完成（只读试算，未改动线上配置）')
    } catch (e) {
      toast.error(e)
    } finally {
      setComparing(false)
    }
  }

  return (
    <MonitoringLayout
      title={`历史回放验证 · ${watch?.name ?? '加载中…'}`}
      subtitle="按当时可用的历史周期模拟，不更改检查记录或发送通知"
      hasDemoData={watch?.name.startsWith('[合成演示]')}
      actions={
        <Link to={`/monitoring/watches?watch=${watchId ?? ''}`} className="btn btn-sm">
          <ArrowLeft size={13} />
          返回指标跟踪
        </Link>
      }
    >
      <div className="flex flex-col gap-5">
        {/* Replay Controls */}
        <section className="rounded-xl border bg-panel p-4">
          <fieldset disabled={running || comparing} onChange={invalidate} className="flex flex-wrap items-end gap-3 text-xs">
            <div>
              <label className="mb-1 block text-2xs text-dim">起始周期（{periodHint}）</label>
              <input
                aria-label="回放起始周期"
                type="text"
                className="field h-8 w-36 mono"
                value={startPeriod}
                onChange={(e) => setStartPeriod(e.target.value)}
              />
            </div>
            <div>
              <label className="mb-1 block text-2xs text-dim">结束周期（{periodHint}）</label>
              <input
                aria-label="回放结束周期"
                type="text"
                className="field h-8 w-36 mono"
                value={endPeriod}
                onChange={(e) => setEndPeriod(e.target.value)}
              />
            </div>
            <div>
              <label className="mb-1 block text-2xs text-dim">配置版本</label>
              <input
                type="number"
                min={1}
                aria-label="配置版本"
                className="field h-8 w-20 tnum"
                value={version ?? ''}
                onChange={(e) => setVersion(Number(e.target.value) || null)}
              />
            </div>
            <label className="inline-flex h-8 items-center gap-2 rounded-md border bg-elev/50 px-3 text-xs text-fg">
              <input
                type="checkbox"
                checked={!fastPreview}
                onChange={(e) => setFastPreview(!e.target.checked)}
              />
              开启完整数据质量核验（推荐正式验收）
            </label>
            <button
              type="button"
              className="btn btn-sm btn-primary h-8"
              disabled={running || !watch || !config || !startPeriod || !endPeriod}
              onClick={() => void runPrimary()}
            >
              <Play size={13} />
              {running ? '正在执行历史回放…' : '运行历史回放'}
            </button>
            {watch && <WatchStateBadge state={watch.state} />}
          </fieldset>

          {watch && !config && <p className="mt-2 text-xs text-warn">请选择已保存的配置版本。</p>}
          {config && <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
            <strong>本次回放 v{version}</strong>
            <span>最新保存 v{watch?.latest_version} · {active ? '载入时生效 v' + active.version : '尚未启用'}</span>
            {active && active.version !== version && (comparable
              ? <button type="button" className="btn btn-sm" data-testid="compare-existing"
                  disabled={running || comparing || !replay} onClick={() => void runPrevious()}>
                  与生效版本 v{active.version} 同期对比
                </button>
              : <span className="text-warn">指标、范围或统计周期不同，请分别核对。</span>)}
          </div>}
          {previous && replay && <div data-testid="version-results" className="mt-3 space-y-2 text-xs">
            {[previous, replay].map(row => <p key={row.version}>
              <b>v{row.version}</b> · {row.start_period} 至 {row.end_period} · 检查 {row.total_checks} 次 · 触发 {row.breach_count} 次 ·
              恢复 {row.recovery_count} 次 · 质量阻断 {row.data_quality_blocked_count} 次 ·
              数据缺失或不足 {row.missing_data_count + row.insufficient_data_count} 次 ·
              触发周期 {row.triggered_dates.join('、') || '无'}
            </p>)}
            <ReplayChanges result={previous} />
          </div>}

          {/* Unverified fast-preview warning */}
          {replay?.unverified_warning && (
            <div
              className="mt-3 flex items-center gap-2 rounded-lg border px-3 py-2 text-xs"
              style={{
                background: 'color-mix(in srgb, var(--warn) 10%, transparent)',
                borderColor: 'color-mix(in srgb, var(--warn) 35%, var(--border))',
                color: 'var(--warn)',
              }}
            >
              <AlertTriangle size={14} className="shrink-0" />
              <span>{replay.unverified_warning}</span>
            </div>
          )}
        </section>

        {hasData === false ? (
          <div className="rounded-xl border border-dashed bg-panel p-8 text-center text-xs text-dim">
            <p className="font-medium text-fg">{emptyHint ?? '当前监控指标在已授权数据源中暂无可用历史数据'}</p>
            <p className="mt-1">请先确认数据表已同步或在「业务建模」中心完成数据源核对。</p>
          </div>
        ) : running && !replay ? (
          <div className="flex h-60 items-center justify-center gap-2 text-sm text-dim">
            <Spinner />
            正在逐期模拟历史数据并执行数据质量核验…
          </div>
        ) : replay ? (
          <>
            <section data-testid="replay-evidence" className="space-y-1 rounded-xl border bg-panel p-4 text-xs">
              <h3 className="text-sm font-medium">{replay.evidence.advice}</h3>
              <p>用当前可读数据模拟 {replay.evidence.periods} 个周期 · 共检查 {replay.total_checks} 次 ·
                可判断 {replay.evidence.usable} 次（覆盖率 {replay.evidence.coverage == null ? '暂无' : (replay.evidence.coverage * 100).toFixed(1) + '%'}） ·
                独立核验通过 {replay.evidence.verified} 次</p>
              <p className="text-dim">同一周期的整体和各对象分别计数。历史补数会影响模拟结果，原检查记录保持不变。</p>
            </section>
            <section className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-7">
              {[
                { label: '回放周期数', val: replay.evidence.periods, color: 'var(--text)' },
                { label: '异常触发次数', val: replay.breach_count, color: 'var(--err)' },
                { label: '连续异常区间', val: replay.consecutive_anomaly_spans.length, color: 'var(--err)' },
                { label: '恢复次数', val: replay.recovery_count, color: 'var(--ok)' },
                { label: '质量阻断次数', val: replay.data_quality_blocked_count, color: 'var(--warn)' },
                { label: '缺数或延迟 / 基准不足', val: replay.missing_data_count + ' / ' + replay.insufficient_data_count, color: 'var(--warn)' },
                { label: '预计归因任务', val: replay.estimated_diagnosis_jobs, color: 'var(--accent)' },
              ].map((s) => (
                <div key={s.label} className="rounded-xl border bg-panel px-3.5 py-3">
                  <div className="text-2xs text-dim">{s.label}</div>
                  <div className="mt-1 text-xl font-semibold tnum" style={{ color: s.color }}>
                    {s.val}
                  </div>
                </div>
              ))}
            </section>

            {/* Per-Object Subject Selector & Masked Anomaly Alert */}
            {replay.masked_by_overall_anomalies && replay.masked_by_overall_anomalies.length > 0 && (
              <section
                className="rounded-xl border p-4 text-xs"
                style={{
                  background: 'color-mix(in srgb, var(--err) 8%, transparent)',
                  borderColor: 'color-mix(in srgb, var(--err) 35%, var(--border))',
                }}
              >
                <div className="flex items-center gap-2 font-semibold text-[var(--err)]">
                  <AlertTriangle size={15} />
                  发现 {replay.masked_by_overall_anomalies.length} 次被整体汇总值掩盖的单对象异常
                </div>
                <p className="mt-1 text-dim">
                  以下周期整体指标未超阈值，部分对象已触发异常
                </p>
                <div className="mt-2 flex flex-wrap gap-2">
                  {replay.masked_by_overall_anomalies.slice(0, 8).map((m, i) => (
                    <span key={i} className="rounded-md border bg-panel px-2.5 py-1 text-2xs text-fg">
                      <b className="mono">{m.period}</b> · <b>{m.scope_label}</b>：
                      对象值 {m.object_value != null ? m.object_value.toFixed(2) : '—'}（变化{' '}
                      {m.object_delta != null ? m.object_delta.toFixed(2) : '—'}），整体值{' '}
                      {m.overall_value != null ? m.overall_value.toFixed(2) : '—'}（{m.overall_gate_status ?? '正常'}）
                    </span>
                  ))}
                </div>
              </section>
            )}

            {replay.by_subject && replay.by_subject.length > 0 && (
              <section className="rounded-xl border bg-panel p-4">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold text-fg">
                    逐对象独立回放结果（共 {replay.subject_count ?? replay.by_subject.length} 个对象，切换查看单对象曲线）
                  </h3>
                  <div className="flex flex-wrap gap-1.5">
                    {replay.overall_replay && (
                      <button
                        type="button"
                        onClick={() => setSelectedSubjectHash('__primary__')}
                        className={`rounded-full border px-2.5 py-1 text-2xs ${
                          selectedSubjectHash === '__primary__'
                            ? 'border-[var(--accent)] bg-[var(--accent)] text-white font-medium'
                            : 'bg-elev/50 text-fg'
                        }`}
                      >
                        整体汇总（触发 {replay.overall_replay.breach_count}）
                      </button>
                    )}
                    {replay.by_subject.map((s) => (
                      <button
                        key={s.scope_hash}
                        type="button"
                        onClick={() => setSelectedSubjectHash(s.scope_hash)}
                        className={`rounded-full border px-2.5 py-1 text-2xs ${
                          selectedSubjectHash === s.scope_hash
                            ? 'border-[var(--accent)] bg-[var(--accent)] text-white font-medium'
                            : s.breach_count > 0
                              ? 'border-[var(--err)]/40 bg-[var(--err)]/10 text-[var(--err)]'
                              : 'bg-elev/50 text-fg'
                        }`}
                      >
                        {s.scope_label}（触发 {s.breach_count}）
                      </button>
                    ))}
                  </div>
                </div>
              </section>
            )}

            {/* Primary Replay Curve */}
            {(() => {
              const activeDaily =
                selectedSubjectHash !== '__primary__' && replay.by_subject
                  ? (replay.by_subject.find((s) => s.scope_hash === selectedSubjectHash)?.daily_details ?? replay.daily_details)
                  : replay.daily_details
              return (
            <section className="rounded-xl border bg-panel p-4">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <ShieldCheck
                    size={15}
                    style={{ color: replay.reconciliation_executed ? 'var(--ok)' : 'var(--warn)' }}
                  />
                  <h2 className="text-sm font-semibold text-fg">
                    实际指标曲线 vs 对比基准曲线（{replay.start_period} ~ {replay.end_period}）
                  </h2>
                </div>
                <span className="text-2xs text-dim">
                  核验模式：<b>{replay.evidence.status === 'preview' ? '快速预览（未核验）' : '已执行复算 ' + replay.evidence.reconciliations + ' 次'}</b> · 发送通知：0
                </span>
              </div>
              <TrendComparisonChart
                points={activeDaily.map((d) => ({
                  period: d.period,
                  value: d.value,
                  expected: d.expected_value,
                  gate_status: d.gate_status,
                }))}
                unit={activeDaily[0]?.unit || unit}
                height={230}
              />
            </section>
              )
            })()}

            {/* Interactive What-If Rule Comparison */}
            {comparison && (
            <section className="rounded-xl border bg-panel p-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                  <GitCompare size={15} className="text-accent" />
                  <h3 className="text-sm font-semibold text-fg">调整阈值后，会多报或少报哪些提醒？</h3>
                </div>
                <fieldset disabled={comparing} onChange={() => setCompareReplay(null)} className="flex flex-wrap items-center gap-2 text-xs">
                  <label className="text-2xs text-dim">对比方案阈值（{comparison.label}）</label>
                  <input
                    aria-label="对比方案阈值"
                    type="number"
                    step="0.5"
                    className="field h-7 w-20 tnum"
                    value={compareDrop}
                    onChange={(e) => setCompareDrop(e.target.value === '' ? '' : Number(e.target.value))}
                  />
                  <label className="text-2xs text-dim">连续期数</label>
                  <input
                    type="number"
                    min={1}
                    max={14}
                    className="field h-7 w-16 tnum"
                    value={compareConsec}
                    onChange={(e) => setCompareConsec(e.target.value === '' ? '' : Number(e.target.value))}
                  />
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    disabled={comparing || !canCompare}
                    onClick={() => void runCompare()}
                  >
                    {comparing ? '回放中…' : '对比回放'}
                  </button>
                </fieldset>
              </div>

              {compareReplay && <ReplayChanges result={compareReplay} />}
              {compareReplay && (
                <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs tnum">
                  <div className="rounded-lg border bg-elev/40 p-3">
                    <div className="font-semibold text-fg">方案 A（当前保存版本 v{replay.version}）</div>
                    <div className="mt-1.5 flex flex-wrap gap-3 text-2xs text-dim">
                      <span>触发 <b className="text-[var(--err)]">{replay.breach_count}</b> 次</span>
                      <span>异常区间 <b>{replay.consecutive_anomaly_spans.length}</b> 段</span>
                      <span>预计归因 <b>{replay.estimated_diagnosis_jobs}</b> 次</span>
                      <span>质量阻断 <b>{replay.data_quality_blocked_count}</b> 次</span>
                    </div>
                    <div className="mt-1 mono text-[11px] text-faint">
                      触发周期：{replay.triggered_dates.join(', ') || '无'}
                    </div>
                  </div>
                  <div className="rounded-lg border bg-elev/40 p-3" style={{ borderColor: 'color-mix(in srgb, var(--accent) 40%, var(--border))' }}>
                    <div className="font-semibold text-accent">
                      方案 B（模拟阈值 {compareDrop} {comparison.label} · 连续 {compareConsec} 期）
                    </div>
                    <div className="mt-1.5 flex flex-wrap gap-3 text-2xs text-dim">
                      <span>触发 <b className="text-[var(--err)]">{compareReplay.breach_count}</b> 次</span>
                      <span>异常区间 <b>{compareReplay.consecutive_anomaly_spans.length}</b> 段</span>
                      <span>预计归因 <b>{compareReplay.estimated_diagnosis_jobs}</b> 次</span>
                      <span>质量阻断 <b>{compareReplay.data_quality_blocked_count}</b> 次</span>
                    </div>
                    <div className="mt-1 mono text-[11px] text-faint">
                      触发周期：{compareReplay.triggered_dates.join(', ') || '无'}
                    </div>
                  </div>
                </div>
              )}
            </section>
            )}

            {/* Historical Events & Quality Block Details Table */}
            <section className="rounded-xl border bg-panel p-4">
              <h3 className="mb-3 text-sm font-semibold text-fg">历史异常、恢复与质量阻断明细</h3>
              <div className="max-h-80 overflow-auto">
                <table className="w-full border-collapse text-left text-xs tnum">
                  <thead className="sticky top-0 bg-panel">
                    <tr className="border-b text-2xs text-faint">
                      <th className="py-2 pr-3 font-medium">周期</th>
                      <th className="py-2 pr-3 font-medium">实际值</th>
                      <th className="py-2 pr-3 font-medium">基准值（对比期）</th>
                      <th className="py-2 pr-3 font-medium">偏离</th>
                      <th className="py-2 pr-3 font-medium">判定</th>
                      <th className="py-2 pr-3 font-medium">可信级别</th>
                      <th className="py-2 font-medium">说明</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y">
                    {replay.daily_details
                      .filter((d) => d.gate_status !== 'normal')
                      .map((d) => (
                        <tr key={d.period} className="hover:bg-hover/40">
                          <td className="py-2 pr-3 mono whitespace-nowrap">{d.period}</td>
                          <td className="py-2 pr-3 font-medium whitespace-nowrap">
                            {d.value != null ? `${d.value.toFixed(2)}${d.unit}` : '缺失'}
                          </td>
                          <td className="py-2 pr-3 text-dim whitespace-nowrap">
                            {d.expected_value != null ? `${d.expected_value.toFixed(2)}${d.unit}` : '—'}
                            {d.actual_base_period && <span className="ml-1 mono text-2xs text-faint">({d.actual_base_period})</span>}
                          </td>
                          <td className="py-2 pr-3 whitespace-nowrap">
                            {d.delta_vs_expected != null ? `${d.delta_vs_expected > 0 ? '+' : ''}${d.delta_vs_expected.toFixed(2)}` : '—'}
                          </td>
                          <td className="py-2 pr-3 whitespace-nowrap"><GateBadge status={d.gate_status} /></td>
                          <td className="py-2 pr-3 whitespace-nowrap"><TrustBadge level={d.trust_level} compact /></td>
                          <td className="py-2 text-2xs text-dim">{d.reasons.join('；')}</td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </div>
            </section>
          </>
        ) : null}
      </div>
    </MonitoringLayout>
  )
}
