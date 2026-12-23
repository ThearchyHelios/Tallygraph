import { useEffect, useState } from 'react'
import clsx from 'clsx'
import { Database, FileSpreadsheet, Plug, RefreshCw, Table2 } from 'lucide-react'
import { api, ApiError } from '../../api/client'
import { modelingApi } from '../../api/modeling'
import type { DataSourcePreflightResult, ModelingOnboardingState } from '../../api/modeling'
import type { IntrospectJob, IntrospectJobBrief } from '../../types'
import { toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { SchemaBrowser } from '../SchemaBrowser'

type LinkedSource = ModelingOnboardingState['linked_sources'][number]

export function ConnectionReport({ result }: { result: DataSourcePreflightResult }) {
  return (
    <div className="rounded-lg border bg-panel p-3 text-2xs space-y-2 break-words" role="status">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className={clsx('font-medium', result.ok ? 'text-[var(--ok)]' : 'text-[var(--err)]')}>
          {result.summary}
        </span>
        <span className="tnum text-dim">{result.elapsed_ms} ms</span>
      </div>
      <details open={!result.ok}>
        <summary className="cursor-pointer text-dim">查看体检明细</summary>
        <ol className="mt-2 space-y-2">
          {result.checks.map((check) => (
            <li key={check.key} className="grid gap-1 sm:grid-cols-[10rem_1fr]">
              <span className={check.status === 'failed' ? 'text-[var(--err)]' : 'text-fg'}>{check.label}</span>
              <span className="min-w-0 break-all text-dim">{check.message === result.summary ? '未通过' : check.message}</span>
              {check.fix_hint && check.fix_hint !== result.next_action && <span className="sm:col-start-2 text-fg">{check.fix_hint}</span>}
            </li>
          ))}
        </ol>
      </details>
      {result.next_action && <div className="text-dim">{result.next_action}</div>}
    </div>
  )
}

function running(job?: IntrospectJob | IntrospectJobBrief | null) {
  return job?.status === 'queued' || job?.status === 'running'
}

export function LinkedSourceCard({
  source, canConfigure, onDataUpdated, recentJob,
}: {
  source: LinkedSource
  canConfigure: boolean
  onDataUpdated: () => Promise<void>
  recentJob?: IntrospectJobBrief | null
}) {
  const { id, name, enabled, readonly, origin, table_count: count } = source
  const [expanded, setExpanded] = useState(false)
  const [checking, setChecking] = useState(false)
  const [report, setReport] = useState<DataSourcePreflightResult | null>(null)
  const [starting, setStarting] = useState(false)
  const [job, setJob] = useState<IntrospectJob | IntrospectJobBrief | null>(recentJob ?? null)
  const [pollError, setPollError] = useState(false)
  const manual = origin === 'manual'
  const active = running(job)
  const busy = checking || starting || active
  const failed = source.last_check_ok === false
  const health = !enabled ? '已停用' : failed ? '体检未通过' : source.last_check_ok ? '连接正常'
    : origin === 'upload' ? '已导入' : '尚未体检'
  const Icon = origin === 'upload' ? FileSpreadsheet : Database

  useEffect(() => {
    if (recentJob && running(recentJob)) setJob(recentJob)
  }, [recentJob?.id, recentJob?.status])

  // A 202 only means the job was accepted. Follow the same job through a reload,
  // and refresh the workspace once the server has published its schema.
  useEffect(() => {
    if (!canConfigure || !active || !job || pollError) return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      try {
        const out = await api.datasources.introspectJob(id, job.id)
        if (!live) return
        if (running(out.job)) {
          setJob(out.job)
          timer = setTimeout(poll, 1000)
          return
        }
        setJob(out.job)
        setReport(null)
        await onDataUpdated()
        if (out.job.status === 'succeeded' && out.source.table_count) {
          toast.ok(`「${name}」已同步 ${out.source.table_count} 张表或视图`)
        } else if (out.job.status === 'partial') {
          toast.warn(`「${name}」已同步 ${out.job.counts.ok} 张表，${out.job.counts.failed} 张读取失败`)
        } else {
          toast.warn(out.job.error || out.source.schema_error || '本次同步未取得可用表结构，请检查探查范围和读取权限。')
        }
      } catch (error) {
        if (!live) return
        setPollError(true)
        toast.error(error)
      }
    }
    timer = setTimeout(poll, 500)
    return () => { live = false; clearTimeout(timer) }
  }, [id, name, job?.id, active, pollError, canConfigure, onDataUpdated])

  const synchronize = async () => {
    setStarting(true)
    try {
      const { job } = await api.datasources.introspect(id)
      setJob(job)
      if (!running(job)) {
        setReport(null)
        await onDataUpdated()
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === 'introspect_busy') {
        const active = await api.datasources.activeIntrospectJob(id).catch(() => null)
        if (active?.job) {
          setJob(active.job)
          return
        }
      }
      toast.error(error)
      await onDataUpdated()
    } finally {
      setStarting(false)
    }
  }

  const check = async () => {
    setChecking(true)
    setReport(null)
    try {
      const result = await modelingApi.preflightDatasourceSaved(id)
      setReport(result)
      await onDataUpdated()
    } catch (error) {
      toast.error(error)
    } finally {
      setChecking(false)
    }
  }

  return (
    <article aria-label={`数据源 ${name}`} className="min-w-0 overflow-hidden rounded-lg border bg-elev/30">
      <div className="space-y-3 p-3.5">
        <header className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <Icon size={15} className="text-accent" aria-hidden />
          <h3 className="break-all text-sm font-semibold text-fg">{name}</h3>
          <span className="text-dim">
            {origin === 'upload' ? '上传表格' : source.kind === 'oracle' ? 'Oracle' : source.kind}
            {' · '}{readonly ? '只读' : '可写'} · 已关联
          </span>
        </header>
        <dl className="grid grid-cols-2 gap-x-3 gap-y-2 sm:grid-cols-[1fr_1fr_1.5fr]">
          <div>
            <dt className="text-2xs text-dim">连接状态</dt>
            <dd title={source.last_checked_at ? formatDateTime(source.last_checked_at) : undefined}
              className={clsx('mt-1 font-medium', !enabled || failed ? 'text-[var(--err)]'
                : source.last_check_ok ? 'text-[var(--ok)]' : 'text-fg')}>{health}</dd>
          </div>
          <div>
            <dt className="text-2xs text-dim">{source.schema_stale || !enabled || failed ? '上次同步表数' : '可用表'}</dt>
            <dd className="mt-1 tnum font-medium text-fg">{count} 张</dd>
          </div>
          <div className="col-span-2 sm:col-span-1">
            <dt className="text-2xs text-dim">最近同步</dt>
            <dd className="mt-1 tnum text-fg">{source.schema_synced_at ? formatDateTime(source.schema_synced_at) : '暂无同步记录'}</dd>
          </div>
        </dl>
        {!report && failed && source.last_error && <p className="break-all text-[var(--err)]">{source.last_error}</p>}
        {canConfigure && enabled && manual && !active && (source.schema_stale || !count) && (
          <p className="text-[var(--warn)]">请同步表结构，以便建模时识别当前连接中的表和字段。</p>
        )}
        {canConfigure && (
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn btn-xs" disabled={!count} aria-expanded={expanded}
              onClick={() => setExpanded(!expanded)}>
              <Table2 size={13} />{expanded ? '收起表结构' : '查看表结构'}
            </button>
            <button type="button" className="btn btn-xs" disabled={busy || !enabled} onClick={() => void check()}>
              <Plug size={13} />{checking ? '体检中…' : '重新体检'}
            </button>
            {manual && (pollError ? (
              <button type="button" className="btn btn-xs" onClick={() => setPollError(false)}>重新获取同步进度</button>
            ) : (
              <button type="button" className="btn btn-xs" disabled={busy || !enabled} onClick={() => void synchronize()}>
                <RefreshCw size={12} className={starting || active ? 'animate-spin' : ''} />
                {starting ? '启动同步…' : active ? `同步中 ${job?.done}/${job?.total}` : '同步表结构'}
              </button>
            ))}
          </div>
        )}
        {canConfigure && report && <ConnectionReport result={report} />}
      </div>
      {canConfigure && expanded && count > 0 && <SchemaBrowser row={source} expandFirst />}
    </article>
  )
}
