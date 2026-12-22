import { useEffect, useState } from 'react'
import clsx from 'clsx'
import {
  AlertTriangle,
  ArrowRight,
  Calendar,
  CheckCircle2,
  Clock,
  Database,
  Download,
  FileSpreadsheet,
  FolderOpen,
  LogOut,
  Plug,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Upload,
  Wrench,
  X,
} from 'lucide-react'
import { modelingApi } from '../../api/modeling'
import type {
  DataSourcePreflightResult,
  ModelingBusinessSettings,
  ModelingDocumentChangeImpact,
  ModelingOnboardingState,
  ModelingSamplePack,
  ModelingWorkspaceDetail,
} from '../../api/modeling'
import { toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'

type TabKey = 'import' | 'questions' | 'graph' | 'verify' | 'maintenance'

// ---------------------------------------------------------------------------
// 1. Guided 6-Step Progress Bar + Current Blocker Card + Save & Exit
// ---------------------------------------------------------------------------

export function GuidedOnboardingBanner({
  detail,
  activeTab,
  onJumpTab,
  onSaveAndExit,
  onRetryAnalyze,
  onRetryVerify,
  busy,
}: {
  detail: ModelingWorkspaceDetail
  activeTab: TabKey
  onJumpTab: (tab: TabKey) => void
  onSaveAndExit: (note: string) => Promise<void>
  onRetryAnalyze: () => Promise<void>
  onRetryVerify: () => Promise<void>
  busy: string | null
}) {
  const ob: ModelingOnboardingState | undefined = detail.onboarding_state
  const [draftNote, setDraftNote] = useState(ob?.draft_checkpoint?.draft_note || '')
  const [showNoteBox, setShowNoteBox] = useState(false)

  useEffect(() => {
    setDraftNote(ob?.draft_checkpoint?.draft_note || '')
  }, [detail.id, ob?.draft_checkpoint?.draft_note])

  if (!ob) return null

  return (
    <section className="rounded-xl border bg-panel p-4 flex flex-col gap-3.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span
            className="rounded-full px-2.5 py-0.5 text-[11px] font-semibold"
            style={{
              background: ob.is_rehearsal
                ? 'color-mix(in srgb, var(--warn) 14%, transparent)'
                : 'color-mix(in srgb, var(--accent) 14%, transparent)',
              color: ob.is_rehearsal ? 'var(--warn)' : 'var(--accent)',
            }}
          >
            {ob.is_rehearsal ? '隔离演练空间（纯合成数据）' : '正式业务建模空间'}
          </span>
          <span className="font-semibold text-fg">{detail.name}</span>
          {ob.draft_checkpoint?.saved_at && (
            <span className="text-2xs text-dim">
              上次保存进度：{formatDateTime(ob.draft_checkpoint.saved_at)}
              {ob.draft_checkpoint.draft_note ? `（备忘：${ob.draft_checkpoint.draft_note}）` : ''}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {showNoteBox ? (
            <div className="flex items-center gap-1.5">
              <input
                className="field h-7 w-52 text-2xs"
                value={draftNote}
                onChange={(e) => setDraftNote(e.target.value)}
                placeholder="可选：留下待继续的备忘说明"
              />
              <button
                type="button"
                className="btn btn-xs btn-primary"
                disabled={busy === 'save-exit'}
                onClick={() => void onSaveAndExit(draftNote)}
              >
                <LogOut size={12} />
                {busy === 'save-exit' ? '保存中…' : '确认保存并退出'}
              </button>
              <button type="button" className="btn btn-xs btn-ghost" onClick={() => setShowNoteBox(false)}>
                取消
              </button>
            </div>
          ) : (
            <button
              type="button"
              className="btn btn-xs"
              disabled={busy === 'save-exit'}
              onClick={() => setShowNoteBox(true)}
            >
              <LogOut size={12} />
              保存进度并退出
            </button>
          )}
        </div>
      </div>

      {/* 6-Step Horizontal Onboarding Progress */}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        {ob.steps.map((st) => {
          const isDone = st.status === 'done'
          const isBlocked = st.status === 'blocked'
          const isCurrent = st.status === 'current'
          const targetTab: TabKey =
            st.key === 'data_source' || st.key === 'documents' || st.key === 'analyze'
              ? 'import'
              : st.key === 'confirm'
                ? 'questions'
                : 'verify'
          return (
            <button
              key={st.key}
              type="button"
              onClick={() => onJumpTab(targetTab)}
              className={clsx(
                'flex flex-col items-start gap-1 rounded-lg border px-3 py-2 text-left transition-colors',
                isBlocked
                  ? 'border-[var(--err)]/45 bg-[var(--err)]/6'
                  : isDone
                    ? 'border-[var(--ok)]/35 bg-[var(--ok)]/6'
                    : isCurrent
                      ? 'border-[var(--accent)] bg-accent/8'
                      : 'bg-elev/30 hover:bg-hover/40',
              )}
            >
              <div className="flex w-full items-center justify-between gap-1">
                <span className="font-semibold text-fg text-2xs">{st.label}</span>
                {isDone ? (
                  <CheckCircle2 size={13} className="shrink-0 text-[var(--ok)]" />
                ) : isBlocked ? (
                  <AlertTriangle size={13} className="shrink-0 text-[var(--err)]" />
                ) : (
                  <Clock size={13} className="shrink-0 text-dim" />
                )}
              </div>
              <span className="line-clamp-2 text-[10px] text-dim">{st.summary}</span>
            </button>
          )
        })}
      </div>

      {/* Active Blockers & Actionable Remediation */}
      {(ob.config_advisories?.length ?? 0) > 0 && (
        <div className="space-y-1.5">
          {ob.config_advisories!.map((adv) => (
            <div
              key={adv.code}
              className="flex items-start gap-2 rounded-lg border px-3 py-2 text-2xs"
              style={{
                borderColor:
                  adv.level === 'warning'
                    ? 'color-mix(in srgb, var(--warn) 45%, var(--border))'
                    : 'color-mix(in srgb, var(--accent) 35%, var(--border))',
                background:
                  adv.level === 'warning'
                    ? 'color-mix(in srgb, var(--warn) 7%, var(--bg-panel))'
                    : 'color-mix(in srgb, var(--accent) 5%, var(--bg-panel))',
              }}
            >
              <AlertTriangle
                size={13}
                className={clsx('mt-0.5 shrink-0', adv.level === 'warning' ? 'text-[var(--warn)]' : 'text-accent')}
              />
              <div className="min-w-0">
                <span className="font-semibold text-fg">{adv.title}：</span>
                <span className="text-dim">{adv.message}</span>
              </div>
            </div>
          ))}
        </div>
      )}
      {ob.blockers.length > 0 ? (
        <div
          className="rounded-lg border px-3.5 py-2.5 space-y-2"
          style={{
            borderColor: 'color-mix(in srgb, var(--warn) 45%, var(--border))',
            background: 'color-mix(in srgb, var(--warn) 7%, var(--bg-panel))',
          }}
        >
          <div className="flex items-center gap-1.5 font-semibold text-[var(--warn)]">
            <AlertTriangle size={14} />
            <span>当前受阻项与修复指引（共 {ob.blockers.length} 项）</span>
          </div>
          <div className="space-y-1.5">
            {ob.blockers.map((b) => (
              <div
                key={b.code}
                className="flex flex-wrap items-center justify-between gap-2 rounded border bg-panel px-3 py-2 text-2xs"
              >
                <div className="min-w-0 space-y-0.5">
                  <div className="font-semibold text-fg">{b.title}</div>
                  <div className="text-dim">原因：{b.reason}</div>
                  <div className="text-accent">如何修复：{b.fix_action}</div>
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  {b.can_retry && b.step_key === 'reconcile' && (
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={busy === 'verify'}
                      onClick={() => void onRetryVerify()}
                    >
                      <RefreshCw size={11} />
                      重试试算对账
                    </button>
                  )}
                  {b.can_retry && b.step_key === 'data_source' && (
                    <button
                      type="button"
                      className="btn btn-xs"
                      disabled={busy === 'analyze'}
                      onClick={() => void onRetryAnalyze()}
                    >
                      <RefreshCw size={11} />
                      重新探查
                    </button>
                  )}
                  {b.target_tab !== activeTab && (
                    <button
                      type="button"
                      className="btn btn-xs"
                      onClick={() => onJumpTab(b.target_tab)}
                    >
                      前往处理
                      <ArrowRight size={11} />
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3.5 py-2 text-2xs"
          style={{
            borderColor: 'color-mix(in srgb, var(--ok) 35%, var(--border))',
            background: 'color-mix(in srgb, var(--ok) 6%, var(--bg-panel))',
          }}
        >
          <span className="flex items-center gap-1.5 text-[var(--ok)] font-medium">
            <CheckCircle2 size={14} />
            {ob.current_step_key === 'ready'
              ? '当前空间已完成数据接入、规则确认、独立对账与发布，可直接前往智能监控工作台追踪指标。'
              : '前置规则与对账无阻断项，可预览发布影响并正式发布到线上。'}
          </span>
          {activeTab !== 'verify' && (
            <button type="button" className="btn btn-xs btn-primary" onClick={() => onJumpTab('verify')}>
              前往预览与发布 <ArrowRight size={11} />
            </button>
          )}
        </div>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
// 2. Downloadable Pure Synthetic Sample Packs & Blank-Input Guide Modal
// ---------------------------------------------------------------------------

export function SamplePacksDrawer({
  open,
  onClose,
}: {
  open: boolean
  onClose: () => void
}) {
  const [packs, setPacks] = useState<ModelingSamplePack[]>([])
  const [note, setNote] = useState('')
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!open) return
    setLoading(true)
    modelingApi
      .listSamples()
      .then((res) => {
        setPacks(res.packs || [])
        setNote(res.isolation_note || '')
      })
      .catch((e) => toast.error(e))
      .finally(() => setLoading(false))
  }, [open])

  if (!open) return null

  return (
    <section className="rounded-xl border border-[var(--accent)]/40 bg-panel p-5 flex flex-col gap-4 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Download size={16} className="text-accent" />
          <div>
            <h2 className="text-sm font-semibold text-fg">可下载纯合成演练样例包与空白接入说明</h2>
            <p className="text-2xs text-dim">
              {note || '全部样例均为纯合成演练文件，下载不会写入或改动任何正式业务建模空间。'}
            </p>
          </div>
        </div>
        <button type="button" className="btn btn-xs btn-ghost" onClick={onClose}>
          <X size={13} /> 收起
        </button>
      </div>

      {loading ? (
        <div className="py-6 text-center text-dim">正在加载样例清单…</div>
      ) : (
        <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
          {packs.map((pack) => (
            <div key={pack.pack_id} className="min-w-0 overflow-hidden rounded-lg border bg-elev/35 p-4 flex flex-col justify-between gap-3">
              <div className="min-w-0 space-y-1.5">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="rounded bg-accent/15 px-1.5 py-0.5 text-[10px] font-medium text-accent">
                    {pack.industry}
                  </span>
                  <span className="rounded border bg-panel px-1.5 py-0.5 text-[10px] text-[var(--warn)]">
                    纯合成样例
                  </span>
                  {pack.renamed_schema && (
                    <span className="rounded border bg-panel px-1.5 py-0.5 text-[10px] text-fg">
                      全匿名改名字段
                    </span>
                  )}
                </div>
                <h3 className="font-semibold text-fg text-xs break-words">{pack.title}</h3>
                <p className="text-2xs text-dim leading-relaxed break-words">{pack.summary}</p>
              </div>
              <div className="space-y-1.5 border-t pt-2.5">
                {pack.files.map((f) => (
                  <a
                    key={f.file_key}
                    href={f.download_url}
                    download={f.filename}
                    className="flex items-center justify-between gap-2 rounded border bg-panel px-2.5 py-1.5 text-2xs hover:border-[var(--accent)] hover:text-accent transition-colors"
                  >
                    <span className="truncate font-medium">{f.label}</span>
                    <span className="inline-flex shrink-0 items-center gap-1 mono text-[10px] text-dim">
                      <Download size={11} /> {f.filename.split('.').pop()?.toUpperCase()}
                    </span>
                  </a>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
// 3. Inline Datasource File Import & 5-Stage Connection Preflight Panel
// ---------------------------------------------------------------------------

export function InlineDataSetupPanel({
  detail,
  datasources,
  onDataUpdated,
}: {
  detail: ModelingWorkspaceDetail
  datasources: Array<{ id: string; name: string; kind: string; table_count?: number; origin?: string }>
  onDataUpdated: () => Promise<void>
}) {
  const ob = detail.onboarding_state
  const linked = ob?.linked_sources ?? []
  const canConfigureDb = detail.can_view_technical

  const [mode, setMode] = useState<'excel' | 'database' | 'existing'>('excel')
  const [uploadName, setUploadName] = useState('')
  const [uploadDesc, setUploadDesc] = useState('')
  const [uploadBusy, setUploadBusy] = useState(false)
  const [uploadResult, setUploadResult] = useState<{
    sourceName: string
    tables: Array<{ name: string; rows: number }>
  } | null>(null)
  const [uploadError, setUploadError] = useState<string | null>(null)

  // DB preflight draft state (builder only)
  const [dbName, setDbName] = useState('')
  const [dbKind, setDbKind] = useState<'sqlite' | 'postgresql' | 'mysql' | 'oracle' | 'parquet'>('sqlite')
  const [dbHost, setDbHost] = useState('')
  const [dbPort, setDbPort] = useState('')
  const [dbDatabase, setDbDatabase] = useState('')
  const [dbUser, setDbUser] = useState('')
  const [dbPassword, setDbPassword] = useState('')
  const [dbSchema, setDbSchema] = useState('')
  const [dbReadonly, setDbReadonly] = useState(true)
  const [preflightRes, setPreflightRes] = useState<DataSourcePreflightResult | null>(null)
  const [dbBusy, setDbBusy] = useState(false)
  const [recheckId, setRecheckId] = useState<string | null>(null)
  const [attachBusy, setAttachBusy] = useState(false)

  const handleUploadTableFile = async (file: File) => {
    setUploadError(null)
    setUploadResult(null)
    const cleanSlug =
      uploadName
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9_]+/g, '_')
        .replace(/^[^a-z]+/, '')
        .slice(0, 32) ||
      `ds_${file.name
        .toLowerCase()
        .replace(/\.[^.]+$/, '')
        .replace(/[^a-z0-9_]+/g, '_')
        .replace(/^_+/, '')
        .slice(0, 24) || 'upload'}`

    setUploadBusy(true)
    try {
      const res = await modelingApi.uploadTableDatasource(file, {
        name: cleanSlug,
        description: uploadDesc.trim() || `由「${detail.name}」上传的业务表格数据源`,
      })
      setUploadResult({ sourceName: res.source.name, tables: res.tables || [] })
      if (canConfigureDb) {
        const nextIds = Array.from(new Set([...(detail.source_ids || []), res.source.id]))
        await modelingApi.patchWorkspace(detail.id, { source_ids: nextIds })
      }
      toast.ok(`表格数据源「${res.source.name}」导入成功（${(res.tables || []).length} 张表）并已关联至当前空间`)
      setUploadName('')
      await onDataUpdated()
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      setUploadError(msg)
      toast.error(msg)
    } finally {
      setUploadBusy(false)
    }
  }

  const handleRunPreflight = async () => {
    setDbBusy(true)
    setPreflightRes(null)
    try {
      const res = await modelingApi.preflightDatasourceDraft({
        name: dbName.trim() || 'draft_check',
        kind: dbKind,
        host: dbHost.trim() || undefined,
        port: dbPort.trim() ? Number(dbPort) : undefined,
        database: dbDatabase.trim() || undefined,
        username: dbUser.trim() || undefined,
        password: dbPassword || undefined,
        options: dbSchema.trim() ? { schema: dbSchema.trim() } : {},
        readonly: dbReadonly,
      })
      setPreflightRes(res)
      if (res.ok) toast.ok(res.summary)
      else toast.warn(res.summary)
    } catch (e) {
      toast.error(e)
    } finally {
      setDbBusy(false)
    }
  }

  const handleSaveAndAttachDb = async () => {
    const cleanName = dbName.trim().toLowerCase()
    if (!/^[a-z][a-z0-9_]{0,40}$/.test(cleanName)) {
      toast.warn('数据源英文标识需以小写字母开头，仅含小写字母、数字和下划线（如 mfg_erp_ro）')
      return
    }
    setDbBusy(true)
    try {
      const created = await modelingApi.createDatasource({
        name: cleanName,
        kind: dbKind,
        host: dbHost.trim() || undefined,
        port: dbPort.trim() ? Number(dbPort) : undefined,
        database: dbDatabase.trim() || undefined,
        username: dbUser.trim() || undefined,
        password: dbPassword || undefined,
        options: dbSchema.trim() ? { schema: dbSchema.trim() } : {},
        readonly: dbReadonly,
        description: `建模空间「${detail.name}」接入的只读数据源`,
      })
      const nextIds = Array.from(new Set([...(detail.source_ids || []), created.id]))
      await modelingApi.patchWorkspace(detail.id, { source_ids: nextIds })
      toast.ok(`已保存数据源「${created.name}」、完成只读表结构探查并关联到当前空间`)
      setDbName('')
      setDbPassword('')
      await onDataUpdated()
    } catch (e) {
      toast.error(e)
    } finally {
      setDbBusy(false)
    }
  }

  const handleRecheckSaved = async (sourceId: string) => {
    setRecheckId(sourceId)
    try {
      const res = await modelingApi.preflightDatasourceSaved(sourceId)
      setPreflightRes(res)
      if (res.ok) toast.ok(res.summary)
      else toast.warn(res.summary)
      await onDataUpdated()
    } catch (e) {
      toast.error(e)
    } finally {
      setRecheckId(null)
    }
  }

  const handleToggleAttach = async (sourceId: string, currentlyLinked: boolean) => {
    setAttachBusy(true)
    try {
      const nextIds = currentlyLinked
        ? (detail.source_ids || []).filter((x) => x !== sourceId)
        : Array.from(new Set([...(detail.source_ids || []), sourceId]))
      await modelingApi.patchWorkspace(detail.id, { source_ids: nextIds })
      toast.ok(currentlyLinked ? '已取消该数据源与当前空间的关联' : '已关联数据源并同步表结构')
      await onDataUpdated()
    } catch (e) {
      toast.error(e)
    } finally {
      setAttachBusy(false)
    }
  }

  return (
    <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="flex items-center gap-1.5 text-sm font-semibold text-fg">
            <Database size={15} className="text-accent" />
            第一步：接入业务数据来源（Excel / CSV 导入或只读数据库连接）
          </h2>
          <p className="text-2xs text-dim">
            零 SQL 上手：上传多工作表 Excel/CSV 自动落库为只读数据表，或由搭建人员完成 5 项连接前置体检后关联。
          </p>
        </div>
        <div className="flex items-center gap-1 rounded-lg border bg-elev/50 p-0.5 text-2xs">
          <button
            type="button"
            className={clsx('rounded-md px-2.5 py-1', mode === 'excel' ? 'bg-accent text-white font-medium' : 'text-dim')}
            onClick={() => setMode('excel')}
          >
            导入 Excel / CSV
          </button>
          {canConfigureDb && (
            <>
              <button
                type="button"
                className={clsx('rounded-md px-2.5 py-1', mode === 'database' ? 'bg-accent text-white font-medium' : 'text-dim')}
                onClick={() => setMode('database')}
              >
                配置与测试数据库
              </button>
              <button
                type="button"
                className={clsx('rounded-md px-2.5 py-1', mode === 'existing' ? 'bg-accent text-white font-medium' : 'text-dim')}
                onClick={() => setMode('existing')}
              >
                选用已有数据源 ({datasources.length})
              </button>
            </>
          )}
        </div>
      </div>

      {/* Linked Sources Summary */}
      {linked.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {linked.map((s) => (
            <div key={s.id} className="flex items-center gap-2 rounded-lg border bg-elev/40 px-3 py-1.5 text-2xs">
              <CheckCircle2
                size={13}
                className={s.table_count > 0 && s.last_check_ok !== false ? 'text-[var(--ok)]' : 'text-[var(--warn)]'}
              />
              <span className="font-semibold text-fg">{s.name}</span>
              <span className="mono text-dim">{s.kind} · {s.table_count} 张表</span>
              {s.readonly && <span className="rounded bg-panel border px-1 py-0.5 text-[10px] text-[var(--ok)]">只读</span>}
              {canConfigureDb && (
                <button
                  type="button"
                  className="btn btn-xs btn-ghost px-1.5"
                  disabled={recheckId === s.id}
                  onClick={() => void handleRecheckSaved(s.id)}
                >
                  <Plug size={11} />
                  {recheckId === s.id ? '检测中…' : '连接体检'}
                </button>
              )}
            </div>
          ))}
        </div>
      )}

      {/* Mode A: Excel / CSV Table Import */}
      {mode === 'excel' && (
        <div className="space-y-3">
          {!canConfigureDb && (
            <div className="rounded-lg border border-[var(--warn)]/40 bg-elev/35 px-3 py-2 text-2xs text-[var(--warn)]">
              当前账号为业务人员：如需新建或变更底层数据源连接，请由授权搭建人员完成；您可直接上传下方的业务规范与独立参考核对表。
            </div>
          )}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-2xs text-dim">数据源英文标识（留空按文件名自动生成）</label>
              <input
                className="field mono"
                value={uploadName}
                onChange={(e) => setUploadName(e.target.value)}
                placeholder="如 mfg_teep_trial 或 logistics_sla_trial"
              />
            </div>
            <div>
              <label className="mb-1 block text-2xs text-dim">业务数据说明（可选）</label>
              <input
                className="field"
                value={uploadDesc}
                onChange={(e) => setUploadDesc(e.target.value)}
                placeholder="如：产线 35 天合成产量、报废与停机日志"
              />
            </div>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-dashed bg-elev/40 px-4 py-3">
            <div className="flex items-center gap-2 text-dim">
              <FileSpreadsheet size={16} className="text-accent" />
              <span>上传业务明细数据表（支持多工作表 `.xlsx` 或 `.csv`，自动建为只读可查询表）</span>
            </div>
            <label className={clsx('btn btn-sm btn-primary cursor-pointer', !canConfigureDb && 'opacity-50 pointer-events-none')}>
              <Upload size={13} />
              <span>{uploadBusy ? '正在导入建表…' : '导入数据文件 (.xlsx / .csv)'}</span>
              <input
                type="file"
                data-testid="upload-datasource-file"
                className="hidden"
                accept=".xlsx,.xlsm,.csv,.tsv"
                disabled={uploadBusy || !canConfigureDb}
                onChange={(e) => {
                  const f = e.target.files?.[0]
                  if (f) void handleUploadTableFile(f)
                  e.target.value = ''
                }}
              />
            </label>
          </div>
          {uploadResult && (
            <div className="rounded-lg border border-[var(--ok)]/40 bg-elev/30 px-3 py-2 text-2xs text-[var(--ok)]">
              已导入数据源 <b>{uploadResult.sourceName}</b>：
              {uploadResult.tables.map((t) => `${t.name}（${t.rows} 行）`).join('、')}
            </div>
          )}
          {uploadError && (
            <div className="rounded-lg border border-[var(--err)]/45 bg-[var(--err)]/8 px-3 py-2 text-2xs text-[var(--err)]">
              <b>导入失败：</b>{uploadError}（可修正表格后直接重新选择文件重试）
            </div>
          )}
        </div>
      )}

      {/* Mode B: Database Connection Config & 5-Stage Preflight (Builder only) */}
      {mode === 'database' && canConfigureDb && (
        <div className="space-y-3">
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
            <div>
              <label className="mb-1 block text-2xs text-dim">数据源英文标识 *</label>
              <input className="field mono" value={dbName} onChange={(e) => setDbName(e.target.value)} placeholder="如 erp_ro_db" />
            </div>
            <div>
              <label className="mb-1 block text-2xs text-dim">连接器类型</label>
              <select className="field" value={dbKind} onChange={(e) => setDbKind(e.target.value as typeof dbKind)}>
                <option value="sqlite">SQLite 本地只读库 (.db)</option>
                <option value="postgresql">PostgreSQL 只读连接</option>
                <option value="mysql">MySQL / MariaDB 只读连接</option>
                <option value="oracle">Oracle 只读连接（thin 模式）</option>
                <option value="parquet">Parquet 本地数据文件</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-2xs text-dim">
                {dbKind === 'sqlite' || dbKind === 'parquet' ? '文件绝对路径 *' : dbKind === 'oracle' ? 'service_name / 数据库 *' : '数据库名 *'}
              </label>
              <input
                className="field mono"
                value={dbDatabase}
                onChange={(e) => setDbDatabase(e.target.value)}
                placeholder={dbKind === 'sqlite' ? '/path/to/readonly.db' : dbKind === 'oracle' ? 'ORCLPDB1' : 'analytics'}
              />
            </div>
            {dbKind !== 'sqlite' && dbKind !== 'parquet' && (
              <>
                <div>
                  <label className="mb-1 block text-2xs text-dim">主机地址 (Host) *</label>
                  <input className="field mono" value={dbHost} onChange={(e) => setDbHost(e.target.value)} placeholder="127.0.0.1" />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">端口 (Port)</label>
                  <input className="field mono" value={dbPort} onChange={(e) => setDbPort(e.target.value)} placeholder={dbKind === 'oracle' ? '1521' : dbKind === 'postgresql' ? '5432' : '3306'} />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">目标 Schema（可选）</label>
                  <input className="field mono" value={dbSchema} onChange={(e) => setDbSchema(e.target.value)} placeholder="如 MES_VIEW" />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">只读账号</label>
                  <input className="field" value={dbUser} onChange={(e) => setDbUser(e.target.value)} placeholder="readonly_user" />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">密码（服务端加密存储，绝不回显）</label>
                  <input className="field" type="password" value={dbPassword} onChange={(e) => setDbPassword(e.target.value)} placeholder="••••••" />
                </div>
              </>
            )}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 text-2xs text-dim">
              <input type="checkbox" checked={dbReadonly} onChange={(e) => setDbReadonly(e.target.checked)} />
              <span>强制只读模式（推荐，拦截所有写操作与多语句）</span>
            </label>
            <div className="flex items-center gap-2">
              <button type="button" className="btn btn-sm" disabled={dbBusy} onClick={() => void handleRunPreflight()}>
                <Plug size={13} />
                {dbBusy ? '正在体检…' : '运行 5 项连接与权限测试'}
              </button>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={dbBusy || !preflightRes?.ok}
                onClick={() => void handleSaveAndAttachDb()}
              >
                保存并关联到当前空间
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Mode C: Attach existing datasources */}
      {mode === 'existing' && canConfigureDb && (
        <div className="flex flex-wrap gap-2">
          {datasources.length === 0 ? (
            <span className="text-2xs text-dim">当前环境尚无已保存数据源，可切换到「导入 Excel / CSV」或「配置与测试数据库」。</span>
          ) : (
            datasources.map((ds) => {
              const isLinked = (detail.source_ids || []).includes(ds.id)
              return (
                <button
                  key={ds.id}
                  type="button"
                  disabled={attachBusy}
                  onClick={() => void handleToggleAttach(ds.id, isLinked)}
                  className={clsx(
                    'inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-2xs',
                    isLinked ? 'border-[var(--accent)] bg-accent/10 text-fg font-medium' : 'bg-elev/40 text-dim hover:text-fg',
                  )}
                >
                  <Database size={12} />
                  <span>{ds.name}</span>
                  <span className="mono text-[10px]">({ds.kind})</span>
                  {isLinked && <CheckCircle2 size={12} className="text-accent" />}
                </button>
              )
            })
          )}
        </div>
      )}

      {/* Structured 5-Stage Preflight Result Card */}
      {preflightRes && (
        <div
          className="rounded-lg border p-3.5 space-y-2 text-2xs"
          style={{
            borderColor: preflightRes.ok
              ? 'color-mix(in srgb, var(--ok) 40%, var(--border))'
              : 'color-mix(in srgb, var(--err) 45%, var(--border))',
            background: preflightRes.ok
              ? 'color-mix(in srgb, var(--ok) 6%, var(--bg-panel))'
              : 'color-mix(in srgb, var(--err) 6%, var(--bg-panel))',
          }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className={clsx('font-semibold', preflightRes.ok ? 'text-[var(--ok)]' : 'text-[var(--err)]')}>
              {preflightRes.summary}
            </span>
            <span className="mono text-[10px] text-dim">
              分类：{preflightRes.error_category} · {preflightRes.elapsed_ms}ms
            </span>
          </div>
          <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2 lg:grid-cols-5">
            {preflightRes.checks.map((ck) => (
              <div key={ck.key} className="rounded border bg-panel px-2.5 py-1.5 space-y-0.5">
                <div className="flex items-center justify-between gap-1 font-medium text-fg">
                  <span>{ck.label}</span>
                  <span
                    className="text-[10px]"
                    style={{
                      color:
                        ck.status === 'passed'
                          ? 'var(--ok)'
                          : ck.status === 'failed'
                            ? 'var(--err)'
                            : 'var(--warn)',
                    }}
                  >
                    {ck.status === 'passed' ? '通过' : ck.status === 'failed' ? '失败' : '提醒'}
                  </span>
                </div>
                <div className="text-[10px] text-dim">{ck.message}</div>
                {ck.fix_hint && <div className="text-[10px] text-accent">修复：{ck.fix_hint}</div>}
              </div>
            ))}
          </div>
          {!preflightRes.ok && preflightRes.next_action && (
            <div className="text-fg">下一步建议：{preflightRes.next_action}</div>
          )}
        </div>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
// 4. Document-Change Impact Banner (Metrics, Watches & Sealed History)
// ---------------------------------------------------------------------------

export function DocumentChangeImpactBanner({
  impact,
}: {
  impact: ModelingDocumentChangeImpact | null | undefined
}) {
  if (!impact || !impact.has_existing_model) return null
  return (
    <section
      className="rounded-xl border p-4 space-y-2 text-xs"
      style={{
        borderColor: 'color-mix(in srgb, var(--accent) 40%, var(--border))',
        background: 'color-mix(in srgb, var(--accent) 6%, var(--bg-panel))',
      }}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-semibold text-fg">
          资料变更影响说明：新导入《{impact.changed_doc_title}》后的波及范围
        </span>
        <span className="text-2xs text-dim">{formatDateTime(impact.changed_at)}</span>
      </div>
      <div className="grid grid-cols-1 gap-2 md:grid-cols-3 text-2xs">
        <div className="rounded-lg border bg-panel p-2.5 space-y-1">
          <div className="font-semibold text-fg">受影响候选指标 ({impact.affected_candidates.length})</div>
          <div className="text-dim">
            {impact.affected_candidates.length > 0
              ? impact.affected_candidates.map((c) => `${c.label}${c.needs_reverify ? '（需重验）' : ''}`).join('、')
              : '暂无受影响指标'}
          </div>
        </div>
        <div className="rounded-lg border bg-panel p-2.5 space-y-1">
          <div className="font-semibold text-fg">受影响运行中监控 ({impact.affected_watches.length})</div>
          <div className="text-dim">
            {impact.affected_watches.length > 0
              ? impact.affected_watches.map((w) => `${w.name}（${w.state}，保持原冻结版本）`).join('、')
              : '当前无运行中监控任务受影响'}
          </div>
        </div>
        <div className="rounded-lg border bg-panel p-2.5 space-y-1">
          <div className="font-semibold text-fg">历史分析结果保护</div>
          <div className="text-dim">{impact.historical_results.sealed_reports_note}</div>
        </div>
      </div>
    </section>
  )
}

// ---------------------------------------------------------------------------
// 5. Business Timezone, Calendar, Shift & Event-Window Config Card (Tab 2)
// ---------------------------------------------------------------------------

export function BusinessCalendarSettingsCard({
  detail,
  onSaved,
}: {
  detail: ModelingWorkspaceDetail
  onSaved: (next: ModelingWorkspaceDetail) => void
}) {
  const init = detail.onboarding_state?.business_settings
  const [tz, setTz] = useState(init?.timezone || 'Asia/Shanghai')
  const domainOptions = detail.onboarding_state?.domain_options
  const customPack = typeof init?.domain_pack === 'object' ? init.domain_pack : undefined
  const [packId, setPackId] = useState(typeof init?.domain_pack === 'string' ? init.domain_pack : customPack?.id || 'auto')
  const [calendarRef, setCalendarRef] = useState(init?.calendar_ref || 'standard_daily')
  const [shiftMode, setShiftMode] = useState<ModelingBusinessSettings['shift_mode']>(init?.shift_mode || 'two_shift')
  const [cutoffHour, setCutoffHour] = useState(String(init?.business_day_cutoff_hour ?? 0))
  const [nonWorkDays, setNonWorkDays] = useState<string[]>(init?.non_working_days || [])
  const [nonWorkDatesText, setNonWorkDatesText] = useState((init?.non_working_dates || []).join(', '))
  const [eventLag, setEventLag] = useState(
    init?.event_window_lag_periods === null || init?.event_window_lag_periods === undefined
      ? '0'
      : String(init.event_window_lag_periods),
  )
  const [storedTz, setStoredTz] = useState(init?.stored_timezone || '')
  const [tsKind, setTsKind] = useState<ModelingBusinessSettings['timestamp_kind']>(init?.timestamp_kind || 'auto')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    const s = detail.onboarding_state?.business_settings
    if (!s) return
    setTz(s.timezone || 'Asia/Shanghai')
    setPackId(typeof s.domain_pack === 'string' ? s.domain_pack : s.domain_pack?.id || 'auto')
    setCalendarRef(s.calendar_ref || 'standard_daily')
    setShiftMode(s.shift_mode || 'two_shift')
    setCutoffHour(String(s.business_day_cutoff_hour ?? 0))
    setNonWorkDays(s.non_working_days || [])
    setNonWorkDatesText((s.non_working_dates || []).join(', '))
    setEventLag(
      s.event_window_lag_periods === null || s.event_window_lag_periods === undefined
        ? '0'
        : String(s.event_window_lag_periods),
    )
    setStoredTz(s.stored_timezone || '')
    setTsKind(s.timestamp_kind || 'auto')
  }, [detail.id, detail.revision, detail.onboarding_state?.business_settings])

  const handleSave = async () => {
    setSaving(true)
    try {
      const parsedDates = nonWorkDatesText
        .split(/[,，\s]+/)
        .map((x) => x.trim())
        .filter(Boolean)
      const payload: Partial<ModelingBusinessSettings> = {
        timezone: tz,
        calendar_ref: calendarRef,
        shift_mode: shiftMode,
        business_day_cutoff_hour: Number(cutoffHour) || 0,
        non_working_days: nonWorkDays,
        non_working_dates: parsedDates,
        event_window_lag_periods: eventLag === '' ? null : Number(eventLag),
      }
      if (detail.can_view_technical) {
        if (packId !== customPack?.id) payload.domain_pack = packId
        payload.stored_timezone = storedTz
        payload.timestamp_kind = tsKind
      }
      const next = await modelingApi.patchWorkspace(detail.id, { business_settings: payload })
      onSaved(next)
      toast.ok('已保存业务时区、日历、班次切日与事件时间窗规则（刷新后保留）')
    } catch (e) {
      toast.error(e)
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="rounded-xl border bg-panel p-5 flex flex-col gap-3.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="flex items-center gap-1.5 text-sm font-semibold text-fg">
            <Calendar size={15} className="text-accent" />
            业务时区、运营日历、班次切日与事件关联窗口
          </h3>
          <p className="text-2xs text-dim">
            业务人员可直接确认运营时区、班次与事件回溯范围，系统会自动同步至事件取证规则并在发布时冻结生效。
          </p>
        </div>
        <button type="button" className="btn btn-xs btn-primary" disabled={saving} onClick={() => void handleSave()}>
          <ShieldCheck size={12} />
          {saving ? '保存中…' : '保存日历与事件规则'}
        </button>
      </div>

      {detail.can_view_technical && domainOptions && (
        <div className="flex flex-wrap items-center gap-2 border-t pt-3">
          <label className="flex items-center gap-2">
            <span className="text-2xs text-dim">行业包</span>
            <select className="field" value={packId} onChange={e => setPackId(e.target.value)}>
              <option value="auto">自动识别</option>
              {[...domainOptions.packs, ...(customPack ? [customPack] : [])].map(p => (
                <option key={p.id} value={p.id}>{p.title} v{p.version}</option>
              ))}
            </select>
          </label>
          <span className="text-2xs text-dim">
            上次分析使用{detail.onboarding_state?.selected_pack?.title ?? '的行业包待确认'}。变更后需重新分析和核验。
          </span>
        </div>
      )}
      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
        <label className="flex flex-col gap-1">
          <span className="text-2xs text-dim">业务归属时区</span>
          <select className="field" value={tz} onChange={(e) => setTz(e.target.value)}>
            <option value="Asia/Shanghai">中国标准时间 (Asia/Shanghai, UTC+8)</option>
            <option value="UTC">协调世界时 (UTC)</option>
            <option value="Asia/Tokyo">日本标准时间 (Asia/Tokyo, UTC+9)</option>
            <option value="America/New_York">美东时间 (America/New_York)</option>
            <option value="Europe/Berlin">中欧时间 (Europe/Berlin)</option>
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-2xs text-dim">业务运营日历</span>
          <select className="field" value={calendarRef} onChange={(e) => setCalendarRef(e.target.value)}>
            {Object.entries(domainOptions?.calendars ?? { [calendarRef]: calendarRef }).map(([key, label]) => (
              <option key={key} value={key}>{label}</option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-2xs text-dim">运营时段与业务切日点</span>
          <div className="flex gap-1.5">
            <select
              className="field flex-1"
              value={shiftMode}
              onChange={(e) => setShiftMode(e.target.value as ModelingBusinessSettings['shift_mode'])}
            >
              <option value="single_shift">每日一段</option>
              <option value="two_shift">每日两段</option>
              <option value="three_shift">每日三段</option>
              <option value="continuous_24h">24h 连续</option>
            </select>
            <select className="field w-24" value={cutoffHour} onChange={(e) => setCutoffHour(e.target.value)}>
              <option value="0">00:00</option>
              <option value="6">06:00</option>
              <option value="7">07:00</option>
              <option value="8">08:00</option>
              <option value="9">09:00</option>
            </select>
          </div>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-2xs text-dim">异常事件关联窗口</span>
          <select className="field" value={eventLag} onChange={(e) => setEventLag(e.target.value)}>
            <option value="0">严格当期（lag=0，仅查目标异常期）</option>
            <option value="1">当期及前 1 期（lag=1，覆盖前一日提前征兆）</option>
            <option value="2">当期及前 2 期（lag=2）</option>
          </select>
        </label>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3 border-t pt-2.5 text-2xs">
        <div className="flex flex-wrap items-center gap-3 text-dim">
          <span>允许跳过的非运营日：</span>
          {[
            { k: 'Sat', l: '周六' },
            { k: 'Sun', l: '周日' },
          ].map((d) => {
            const on = nonWorkDays.includes(d.k)
            return (
              <label key={d.k} className="inline-flex items-center gap-1 cursor-pointer text-fg">
                <input
                  type="checkbox"
                  checked={on}
                  onChange={() =>
                    setNonWorkDays((prev) => (on ? prev.filter((x) => x !== d.k) : [...prev, d.k]))
                  }
                />
                <span>{d.l}</span>
              </label>
            )
          })}
          <label className="inline-flex items-center gap-1.5 text-dim ml-2">
            <span>指定非运营日期：</span>
            <input
              className="field mono h-7 text-2xs w-48"
              value={nonWorkDatesText}
              onChange={(e) => setNonWorkDatesText(e.target.value)}
              placeholder="YYYY-MM-DD（逗号分隔）"
            />
          </label>
        </div>

        {detail.can_view_technical && (
          <div className="flex flex-wrap items-center gap-2 text-dim">
            <span>底层时间解析（搭建者）：</span>
            <select
              className="field h-7 text-2xs w-44"
              value={tsKind}
              onChange={(e) => setTsKind(e.target.value as ModelingBusinessSettings['timestamp_kind'])}
            >
              <option value="auto">自动识别偏移/本地</option>
              <option value="explicit_offset">记录自带偏移 (ISO/Z)</option>
              <option value="naive_with_stored_tz">无时区按存储时区解释</option>
              <option value="date_only">纯日期 (YYYY-MM-DD)</option>
              <option value="require_offset_or_stored_tz">严格拒绝未知时区</option>
            </select>
            <input
              className="field mono h-7 text-2xs w-36"
              value={storedTz}
              onChange={(e) => setStoredTz(e.target.value)}
              placeholder="存储时区如 UTC"
            />
          </div>
        )}
      </div>
    </section>
  )
}

// ---------------------------------------------------------------------------
// 6. Proactive Builder Field-Role, Composite-Object & Event Column Mapper
// ---------------------------------------------------------------------------

export function BuilderFieldMappingCard({
  detail,
  onMapped,
}: {
  detail: ModelingWorkspaceDetail
  onMapped: (next: ModelingWorkspaceDetail) => void
}) {
  const schemaTables = detail.onboarding_state?.available_schema_tables ?? {}
  const tableNames = Object.keys(schemaTables)
  const needsMapping = detail.questions.some(
    (q) => q.question_key === 'schema_field_mapping_required' && q.status === 'open',
  )
  const savedRoles = (detail.last_analysis_summary?.confirmed_column_roles ?? {}) as Record<string, unknown>

  const [expanded, setExpanded] = useState(needsMapping)
  const [factTable, setFactTable] = useState(String(savedRoles.fact_table_name ?? tableNames[0] ?? ''))
  const [dateCol, setDateCol] = useState(String(savedRoles.date_column ?? ''))
  const [startCol, setStartCol] = useState('')
  const [endCol, setEndCol] = useState('')
  const [dailyCol, setDailyCol] = useState('')
  const [calendarTable, setCalendarTable] = useState('')
  const [calendarDay, setCalendarDay] = useState('')
  const [calendarPeriod, setCalendarPeriod] = useState('')
  const [calendarScope, setCalendarScope] = useState<Record<string, string>>({})
  const [numCol, setNumCol] = useState(String(savedRoles.numerator_column ?? ''))
  const [denCol, setDenCol] = useState(String(savedRoles.denominator_column ?? ''))
  const [interCol, setInterCol] = useState(String(savedRoles.intermediate_column ?? ''))
  const [parentObjCol, setParentObjCol] = useState(String(savedRoles.parent_object_column ?? ''))
  const [objCol, setObjCol] = useState(String(savedRoles.object_column ?? ''))
  const [subCol, setSubCol] = useState(String(savedRoles.subgrain_column ?? ''))
  const [capCeiling, setCapCeiling] = useState(Boolean(savedRoles.denominator_is_capacity_ceiling))

  const [eventTable, setEventTable] = useState(String(savedRoles.event_table_name ?? ''))
  const [evTsCol, setEvTsCol] = useState(String(savedRoles.event_timestamp_column ?? ''))
  const [evObjCol, setEvObjCol] = useState(String(savedRoles.event_entity_column ?? ''))
  const [evTypeCol, setEvTypeCol] = useState(String(savedRoles.event_type_column ?? ''))
  const [evParentCol, setEvParentCol] = useState(() => {
    const ep = savedRoles.event_parent_columns as Record<string, string> | undefined
    return ep ? Object.values(ep)[0] || '' : ''
  })
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (needsMapping) setExpanded(true)
  }, [needsMapping])

  useEffect(() => {
    const sr = (detail.last_analysis_summary?.confirmed_column_roles ?? {}) as Record<string, unknown>
    const tNames = Object.keys(detail.onboarding_state?.available_schema_tables ?? {})
    setFactTable(String(sr.fact_table_name ?? (tNames[0] || '')))
    setDateCol(String(sr.date_column ?? ''))
    setStartCol(String(sr.start_ts_column ?? ''))
    setEndCol(String(sr.end_ts_column ?? ''))
    setDailyCol(String(sr.denominator_day_column ?? ''))
    setCalendarTable(String(sr.calendar_table ?? ''))
    setCalendarDay(String(sr.calendar_date_column ?? ''))
    setCalendarPeriod(String(sr.calendar_period_column ?? ''))
    setCalendarScope((sr.calendar_scope_columns ?? {}) as Record<string, string>)
    setNumCol(String(sr.numerator_column ?? ''))
    setDenCol(String(sr.denominator_column ?? ''))
    setInterCol(String(sr.intermediate_column ?? ''))
    setParentObjCol(String(sr.parent_object_column ?? ''))
    setObjCol(String(sr.object_column ?? ''))
    setSubCol(String(sr.subgrain_column ?? ''))
    setCapCeiling(Boolean(sr.denominator_is_capacity_ceiling))
    setEventTable(String(sr.event_table_name ?? ''))
    setEvTsCol(String(sr.event_timestamp_column ?? ''))
    setEvObjCol(String(sr.event_entity_column ?? ''))
    setEvTypeCol(String(sr.event_type_column ?? ''))
    const ep = sr.event_parent_columns as Record<string, string> | undefined
    setEvParentCol(ep ? Object.values(ep)[0] || '' : '')
  }, [detail.id, detail.revision, detail.last_analysis_summary, detail.onboarding_state?.available_schema_tables])

  if (!detail.can_view_technical) {
    return (
      <div className="flex items-center gap-2 rounded-xl border bg-panel px-4 py-3 text-2xs text-dim">
        <ShieldAlert size={14} className="shrink-0 text-[var(--warn)]" />
        <span>
          <b>角色权限边界</b>：底层物理字段角色映射（表名与字段名）仅对授权搭建者开放；您无需接触表列名，只需在下方确认业务规则、运营日历与试算结果即可。
        </span>
      </div>
    )
  }

  const factCols = factTable && schemaTables[factTable] ? schemaTables[factTable] : Array.from(new Set(Object.values(schemaTables).flat()))
  const calendarCols = schemaTables[calendarTable] ?? []
  const scopeKeys = [...new Set([parentObjCol, objCol, subCol].filter(Boolean))]
  const evCols = eventTable && schemaTables[eventTable] ? schemaTables[eventTable] : Array.from(new Set(Object.values(schemaTables).flat()))

  const handleSave = async () => {
    setSaving(true)
    try {
      const eventParentMap: Record<string, string> = {}
      if (parentObjCol.trim() && evParentCol.trim()) {
        eventParentMap[parentObjCol.trim()] = evParentCol.trim()
      }
      const next = await modelingApi.saveFieldMappings(detail.id, {
        fact_table_name: factTable.trim() || undefined,
        date_column: dateCol.trim() || undefined,
        start_ts_column: startCol || undefined,
        end_ts_column: endCol || undefined,
        denominator_day_column: dailyCol || undefined,
        calendar_table: calendarTable || undefined,
        calendar_date_column: calendarTable ? calendarDay : undefined,
        calendar_period_column: calendarTable ? calendarPeriod : undefined,
        calendar_scope_columns: calendarTable
          ? Object.fromEntries(scopeKeys.filter(key => calendarScope[key]).map(key => [key, calendarScope[key]]))
          : undefined,
        numerator_column: numCol.trim() || undefined,
        denominator_column: denCol.trim() || undefined,
        intermediate_column: interCol.trim() || undefined,
        parent_object_column: parentObjCol.trim() || undefined,
        object_column: objCol.trim() || undefined,
        subgrain_column: subCol.trim() || undefined,
        event_table_name: eventTable.trim() || undefined,
        event_timestamp_column: evTsCol.trim() || undefined,
        event_entity_column: evObjCol.trim() || undefined,
        event_type_column: evTypeCol.trim() || undefined,
        event_parent_columns: Object.keys(eventParentMap).length > 0 ? eventParentMap : undefined,
        denominator_is_capacity_ceiling: capCeiling,
        reanalyze: true,
      })
      onMapped(next)
      toast.ok('已保存字段角色与复合对象映射并重新生成候选口径与对账结果')
    } catch (e) {
      toast.error(e)
    } finally {
      setSaving(false)
    }
  }

  const renderColSelect = (
    label: string,
    value: string,
    onChange: (v: string) => void,
    cols: string[],
    placeholder: string,
    testId: string,
  ) => (
    <label className="flex flex-col gap-1">
      <span className="text-2xs text-dim">{label}</span>
      {cols.length > 0 ? (
        <select
          data-testid={testId}
          className="field mono text-xs"
          value={value}
          onChange={(e) => onChange(e.target.value)}
        >
          <option value="">（自动识别 / 未指定）</option>
          {cols.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </select>
      ) : (
        <input
          data-testid={testId}
          className="field mono text-xs"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder}
        />
      )}
    </label>
  )

  return (
    <section
      className={clsx(
        'rounded-xl border bg-panel p-5 flex flex-col gap-3 text-xs',
        needsMapping ? 'border-[var(--accent)]/60' : '',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="flex items-center gap-1.5 text-sm font-semibold text-fg">
            <Wrench size={14} className="text-accent" />
            字段角色、复合对象与事件列映射（搭建者专用 · 适配任意改名/匿名表结构）
          </h3>
          <p className="text-2xs text-dim mt-0.5">
            当业务表采用自定义或匿名字段名时，直接通过下拉框指定统计日期、分子、分母、上级复合对象、核心对象与事件列，无需手写 SQL。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button type="button" className="btn btn-xs btn-ghost" onClick={() => setExpanded((v) => !v)}>
            {expanded ? '收起映射面板' : '展开配置字段映射'}
          </button>
          {expanded && (
            <button
              type="button"
              data-testid="save-field-mappings-btn"
              className="btn btn-xs btn-primary"
              disabled={saving}
              onClick={() => void handleSave()}
            >
              {saving ? '重新编译中…' : '保存字段映射并重新建模'}
            </button>
          )}
        </div>
      </div>

      {expanded && (
        <div className="space-y-4 pt-1">
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
            <label className="flex flex-col gap-1">
              <span className="text-2xs text-dim">主指标事实表</span>
              <select
                data-testid="map-fact-table"
                className="field mono text-xs"
                value={factTable}
                onChange={(e) => setFactTable(e.target.value)}
              >
                <option value="">（自动识别）</option>
                {tableNames.map((t) => (
                  <option key={t} value={t}>
                    {t}
                  </option>
                ))}
              </select>
            </label>
            {renderColSelect('统计日期列 *', dateCol, setDateCol, factCols, '如 biz_dt / stat_date', 'map-date-col')}
            {renderColSelect('区间起始时间', startCol, setStartCol, factCols, '选填', 'map-start-col')}
            {renderColSelect('区间结束时间', endCol, setEndCol, factCols, '选填', 'map-end-col')}
            {renderColSelect('整日分母列', dailyCol, setDailyCol, factCols, '按日去重时使用', 'map-day-denominator')}
            {renderColSelect('分子列（产出/达成）*', numCol, setNumCol, factCols, '达成数量', 'map-num-col')}
            {renderColSelect('分母列（总量/产能）*', denCol, setDenCol, factCols, '总量', 'map-den-col')}
            {renderColSelect('中间因子列（可选）', interCol, setInterCol, factCols, '用于因子分解', 'map-inter-col')}
            {renderColSelect('上级对象列', parentObjCol, setParentObjCol, factCols, '可选上级标识', 'map-parent-obj-col')}
            {renderColSelect('核心监控对象列*', objCol, setObjCol, factCols, '对象标识', 'map-obj-col')}
            {renderColSelect('下钻子粒度列', subCol, setSubCol, factCols, '明细层级', 'map-sub-col')}
          </div>

          <label className="inline-flex items-center gap-2 text-2xs text-dim">
            <input type="checkbox" checked={capCeiling} onChange={(e) => setCapCeiling(e.target.checked)} />
            <span>分母为同粒度重复出现的上限列（拆行时按 MAX 去重，不重复累加）</span>
          </label>

          <div className="space-y-2 border-t pt-3">
            <p className="text-2xs font-medium text-fg">统计日期映射</p>
            <p className="text-2xs text-dim">仅在按日历归期时使用。来源日期和范围键须唯一对应一个统计日。运营休息日单独设置。</p>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
              <label className="flex flex-col gap-1">
                <span className="text-2xs text-dim">业务日历表</span>
                <select className="field mono text-xs" value={calendarTable} data-testid="map-calendar-table"
                  onChange={e => {
                    setCalendarTable(e.target.value)
                    setCalendarDay('')
                    setCalendarPeriod('')
                    setCalendarScope({})
                  }}>
                  <option value="">不使用日历映射</option>
                  {tableNames.filter(t => t !== factTable).map(t => <option key={t} value={t}>{t}</option>)}
                </select>
              </label>
              {calendarTable && <>
                {renderColSelect('来源日期 *', calendarDay, setCalendarDay, calendarCols, '请选择', 'map-calendar-day')}
                {renderColSelect('统计日期 *', calendarPeriod, setCalendarPeriod, calendarCols, '请选择', 'map-calendar-period')}
                {scopeKeys.map(key => (
                  <div key={key}>
                    {renderColSelect('关联 ' + key, calendarScope[key] ?? '',
                      value => setCalendarScope(prev => ({ ...prev, [key]: value })),
                      calendarCols, '不限定此范围', 'map-calendar-scope-' + key)}
                  </div>
                ))}
              </>}
            </div>
          </div>
          {/* Optional Event Table Mapping */}
          <div className="border-t pt-3 space-y-2">
            <div className="text-2xs font-medium text-fg">异常事件日志表映射（可选，用于复合对象隔离取证）</div>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-5">
              <label className="flex flex-col gap-1">
                <span className="text-2xs text-dim">事件日志表</span>
                <select
                  data-testid="map-event-table"
                  className="field mono text-xs"
                  value={eventTable}
                  onChange={(e) => setEventTable(e.target.value)}
                >
                  <option value="">（自动识别 / 无事件表）</option>
                  {tableNames.map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>
              </label>
              {renderColSelect('事件时间列', evTsCol, setEvTsCol, evCols, '如 log_ts / event_time', 'map-ev-ts-col')}
              {renderColSelect('事件上级归属列', evParentCol, setEvParentCol, evCols, '可选上级标识', 'map-ev-parent-col')}
              {renderColSelect('事件对象列', evObjCol, setEvObjCol, evCols, '对象标识', 'map-ev-obj-col')}
              {renderColSelect('事件类型/原因列', evTypeCol, setEvTypeCol, evCols, '如 issue_cat / event_type', 'map-ev-type-col')}
            </div>
          </div>
        </div>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
// 7. Workspace Hub (Formal vs Rehearsal Separation + Resume Saved Progress)
// ---------------------------------------------------------------------------

export function WorkspaceHubList({
  workspaces,
  onSelect,
  onCreateNew,
  onOpenSamples,
  canPublish,
  onSeedDemo,
  busy,
}: {
  workspaces: ModelingWorkspaceDetail[] | Array<{
    id: string
    name: string
    description: string
    domain_label: string
    status: string
    revision: number
    active_snapshot_version: number
    last_analysis_summary: Record<string, unknown>
    updated_at: string | null
  }>
  onSelect: (wsId: string, tab?: TabKey) => void
  onCreateNew: () => void
  onOpenSamples: () => void
  canPublish: boolean
  onSeedDemo: () => Promise<void>
  busy: string | null
}) {
  const isRehearsalWs = (name: string) => name.startsWith('[合成演示]') || name.startsWith('[演练]') || name.includes('[演练]')
  const formalList = workspaces.filter((w) => !isRehearsalWs(w.name))
  const rehearsalList = workspaces.filter((w) => isRehearsalWs(w.name))

  const renderCard = (w: (typeof workspaces)[number], rehearsal: boolean) => {
    const cp = (w.last_analysis_summary?.draft_checkpoint ?? {}) as Record<string, unknown>
    const resumeTab = (['import', 'questions', 'graph', 'verify', 'maintenance'].includes(String(cp.last_active_tab || ''))
      ? String(cp.last_active_tab)
      : 'import') as TabKey
    return (
      <div key={w.id} className="rounded-xl border bg-elev/35 p-4 flex flex-col justify-between gap-3 text-xs">
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center justify-between gap-1.5">
            <span className="font-semibold text-fg">{w.name}</span>
            <span
              className="rounded-full px-2 py-0.5 text-[10px] font-medium"
              style={{
                background: rehearsal
                  ? 'color-mix(in srgb, var(--warn) 14%, transparent)'
                  : 'color-mix(in srgb, var(--accent) 14%, transparent)',
                color: rehearsal ? 'var(--warn)' : 'var(--accent)',
              }}
            >
              {rehearsal ? '隔离演练' : '正式空间'}
            </span>
          </div>
          {w.domain_label && <div className="text-2xs text-dim">业务领域：{w.domain_label}</div>}
          {w.description && <p className="line-clamp-2 text-2xs text-dim">{w.description}</p>}
          {Boolean(cp.draft_note) && (
            <div className="rounded bg-panel border px-2 py-1 text-[11px] text-accent">
              上次保存备忘：{String(cp.draft_note)}
            </div>
          )}
        </div>
        <div className="flex items-center justify-between border-t pt-2.5 text-2xs text-dim">
          <span>
            r{w.revision} · 快照 v{w.active_snapshot_version}
            {w.updated_at ? ` · ${formatDateTime(w.updated_at)}` : ''}
          </span>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            onClick={() => onSelect(w.id, resumeTab)}
          >
            <FolderOpen size={12} />
            继续建模
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="flex flex-col gap-5">
      {/* Formal Workspaces */}
      <section className="rounded-xl border bg-panel p-6 flex flex-col gap-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-fg">正式业务建模空间（与演练空间严格隔离）</h2>
            <p className="text-xs text-dim mt-0.5">
              全新环境默认完全空白，不会自动注入演示业务对象。您可以新建空白空间导入业务数据与规范，或先下载纯合成样例包熟悉流程。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="btn btn-sm" onClick={onOpenSamples}>
              <Download size={13} />
              下载纯合成样例与空白说明
            </button>
            <button type="button" className="btn btn-sm btn-primary" onClick={onCreateNew}>
              新建正式建模空间
            </button>
          </div>
        </div>
        {formalList.length === 0 ? (
          <div className="rounded-lg border border-dashed bg-elev/30 p-8 text-center text-xs text-dim space-y-2">
            <div>当前尚无正式业务建模空间（零预置演示对象，完全干净起点）。</div>
            <div>点击右上角「新建正式建模空间」开始您的第一个业务指标建模。</div>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
            {formalList.map((w) => renderCard(w, false))}
          </div>
        )}
      </section>

      {/* Isolated Rehearsal Area */}
      <section className="rounded-xl border bg-panel p-5 flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold text-fg">隔离演练区（纯合成数据，不影响正式空间）</h3>
            <p className="text-2xs text-dim">
              需要离线体验完整建模流程时，可下载纯合成样例包手动上传，或由搭建人员按需创建隔离演练空间。
            </p>
          </div>
          {canPublish && (
            <button
              type="button"
              className="btn btn-xs"
              disabled={busy === 'seed'}
              onClick={() => void onSeedDemo()}
            >
              {busy === 'seed' ? '创建中…' : '按需创建隔离演练空间'}
            </button>
          )}
        </div>
        {rehearsalList.length > 0 && (
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
            {rehearsalList.map((w) => renderCard(w, true))}
          </div>
        )}
      </section>
    </div>
  )
}
