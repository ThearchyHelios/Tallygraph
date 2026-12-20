/**
 * 工作表建模未成功状态卡片（供 WorksheetView 使用）。
 *
 * 诚实展示失败阶段、可读原因、完整原问题与已提取实测数据，提供后台「重新建模」与构建者排障节选，
 * 绝不展示占位方案或伪造的「当前领先」排名。
 */
import { AlertCircle, ArrowLeft, RefreshCw, Square } from 'lucide-react'
import { Link } from 'react-router-dom'
import type { Worksheet } from '../../api/decisions'
import type { PlatformJob } from '../../api/jobs'
import { Spinner } from '../../components/ui'
import { formatParamDisplay } from './format'

const STAGE_LABELS: Record<string, string> = {
  initial_generate: '首次生成',
  repair_retry: '自修重试',
  validation: '确定性校验',
  unexpected: '异常中断',
}

export function WorksheetBuildFailedCard({
  worksheet,
  isBuilder,
  rebuilding,
  activeJob,
  onRebuild,
  onCancelRebuild,
}: {
  worksheet: Worksheet
  isBuilder: boolean
  rebuilding: boolean
  activeJob: PlatformJob | null
  onRebuild: () => void
  onCancelRebuild: () => void
}) {
  const failure = worksheet.build_failure
  const stageLabel = failure?.stage ? STAGE_LABELS[failure.stage] ?? failure.stage : '模型生成'
  const reason = failure?.reason || '模型未能产出通过语法与量纲校验的工作表结构。'
  const fullProblem = worksheet.source_problem || worksheet.problem

  return (
    <section
      className="rounded-lg border p-5 space-y-4 bg-panel"
      style={{ borderColor: 'color-mix(in srgb, var(--st-failed) 45%, var(--border))' }}
      data-worksheet-build-failed=""
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex items-start gap-2.5">
          <AlertCircle size={18} className="mt-0.5 shrink-0" style={{ color: 'var(--st-failed)' }} aria-hidden />
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-sm font-semibold text-fg">建模未成功</h2>
              <span
                className="rounded px-1.5 py-0.5 text-2xs font-medium"
                style={{ color: 'var(--st-failed)', background: 'var(--st-failed-soft)' }}
              >
                {stageLabel}
              </span>
              {failure?.model_id && <span className="mono chip">{failure.model_id}</span>}
              {failure?.elapsed_ms != null && (
                <span className="tnum text-2xs text-faint">耗时 {(failure.elapsed_ms / 1000).toFixed(1)} 秒</span>
              )}
            </div>
            <p className="text-xs leading-relaxed text-fg" data-build-failure-reason="">
              {reason}
            </p>
            <p className="text-2xs text-dim">
              系统已保留本工作表记录，未用通用占位模板替代或输出虚假排序；你可以直接点击「重新建模」，沿用同一工作表编号重试。
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <Link to="/decisions" className="btn btn-xs btn-ghost">
            <ArrowLeft size={12} aria-hidden /> 返回主页
          </Link>
          <button
            type="button"
            className="btn btn-sm btn-primary"
            disabled={rebuilding}
            onClick={onRebuild}
            data-worksheet-rebuild=""
          >
            {rebuilding ? <Spinner size={12} /> : <RefreshCw size={12} aria-hidden />}
            {rebuilding ? '重新建模中…' : '重新建模'}
          </button>
        </div>
      </div>

      {rebuilding && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-3 py-2 text-xs"
          data-worksheet-job-banner=""
        >
          <div className="flex items-center gap-2">
            <Spinner size={13} />
            <span className="font-medium text-fg">{activeJob?.phase || '正在后台重新建模…'}</span>
            {activeJob && (
              <span className="tnum rounded bg-[var(--st-running-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--st-running)]">
                {activeJob.progress_pct}%
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 text-2xs text-faint">
            <span>后台独立执行，切页不中断</span>
            {activeJob && (
              <button type="button" className="btn btn-xs btn-ghost" onClick={onCancelRebuild}>
                <Square size={10} aria-hidden /> 取消
              </button>
            )}
          </div>
        </div>
      )}

      <div className="rounded-md border bg-bg p-3 space-y-1">
        <div className="text-2xs font-medium text-dim">原业务问题全文（方案与约束已完整保留）</div>
        <div className="text-xs leading-relaxed text-fg whitespace-pre-wrap" data-failed-source-problem="">
          {fullProblem}
        </div>
      </div>

      {worksheet.parameters.length > 0 && (
        <div className="rounded-md border bg-bg p-3 space-y-1.5">
          <div className="text-2xs font-medium text-dim">已自动提取的实测数据（重新建模时自动带入）</div>
          <div className="grid gap-1.5 sm:grid-cols-2">
            {worksheet.parameters.map((p) => (
              <div key={p.key} className="flex items-center justify-between gap-2 rounded border bg-panel px-2.5 py-1.5 text-2xs">
                <div className="min-w-0">
                  <div className="truncate font-medium text-fg">{p.label}</div>
                  <div className="truncate text-faint">{p.source}</div>
                </div>
                <span className="tnum shrink-0 font-semibold text-fg">
                  {formatParamDisplay(p.value, p.unit, p.dimension)}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}

      {isBuilder && failure?.draft_excerpt && (
        <details className="rounded-md border bg-bg p-3 text-xs" data-build-failure-excerpt="">
          <summary className="cursor-pointer font-medium text-dim select-none">
            查看失败草稿节选（构建者排障）
          </summary>
          <pre className="mono mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all rounded bg-panel p-2.5 text-2xs text-dim">
            {failure.draft_excerpt}
          </pre>
        </details>
      )}
    </section>
  )
}
