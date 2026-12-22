import { useEffect, useRef, useState } from 'react'
import { Download, RefreshCw, ShieldAlert, ShieldCheck } from 'lucide-react'
import { ApiError } from '../../api/http'
import { monitoringApi, type MonitoringRuntimeSnapshot, type RuntimeFinding } from '../../api/monitoring'
import { Modal } from '../../components/ui'
import { useAuth } from '../../store/auth'
import advice from './snapshotAdvice.json'
import { snapshotStages, snapshotStatus, validSnapshot } from './snapshotValidation'

const messages: Record<string, string[]> = advice
const tone = {
  attention: 'text-[var(--err)]', unknown: 'text-[var(--warn)]',
  inactive: 'text-dim', observed: 'text-[var(--accent)]',
}

function basis({ reason, count }: RuntimeFinding, data: MonitoringRuntimeSnapshot) {
  if (reason === 'scheduler_off') return '当前配置'
  if (['tracking', 'no_tracking', 'watch_errors', 'overdue'].includes(reason)) return `当前 · ${count} 项`
  const period = `近 ${data.window_days} 天`
  if (reason === 'unknown_state') return `当前及${period} · ${count} 个状态`
  if (reason === 'conflicts') return `${period} · ${count} 组`
  if (reason === 'prior_blocks' || reason === 'linked_success') return `${period} · 历史阻断 ${count} 条`
  if (['reports_truncated', 'no_reports'].includes(reason) || Object.hasOwn(data.diagnostics!.report_signals, reason)) {
    return `${period} · 报告 ${count} 份`
  }
  return `${period} · 观察 ${count} 条`
}

function Findings({ data }: { data: MonitoringRuntimeSnapshot }) {
  if (!data.diagnostics) {
    return <p className="rounded-lg border p-3">旧版快照缺少核验依据。无法判断历史恢复、模型调用或事件覆盖。请回到原检查单核对。</p>
  }
  const { findings } = data.diagnostics
  return (
    <section>
      <h3 className="mb-2 flex flex-wrap items-baseline justify-between gap-1 font-semibold">
        分阶段检查
        <span className="text-xs font-normal text-dim">
          需检查 {findings.filter(f => f.status === 'attention').length} 项 · 证据不足 {findings.filter(f => f.status === 'unknown').length} 项
        </span>
      </h3>
      <ul className="divide-y rounded-lg border px-3">
        {findings.map(f => {
          const [title, action] = messages[f.reason]
          return (
            <li key={f.reason} className="grid items-baseline gap-x-3 py-2 text-xs leading-5 sm:grid-cols-[6em_8em_1fr]">
              <div className="flex items-center justify-between font-medium sm:contents">
                <span>{snapshotStages[f.stage]}</span>
                <span className={tone[f.status]}>{snapshotStatus[f.status]}</span>
              </div>
              <div>
                <div className="flex flex-wrap justify-between gap-x-2">
                  <span className="font-medium">{title}</span>
                  <span className="tabular-nums text-dim">{basis(f, data)}</span>
                </div>
                <p className="text-dim">{action}</p>
              </div>
            </li>
          )
        })}
      </ul>
    </section>
  )
}

function Preview({ data, json }: { data: MonitoringRuntimeSnapshot; json: string }) {
  const { current, observations, recent_reports: reports, runtime } = data
  const { watches } = current
  const end = data.generated_at_utc.replace(/(Z|\+00:00)$/, '').replace('T', ' ')
  const startDay = new Date(Date.parse(data.generated_at_utc) - data.window_days * 86_400_000).toISOString().slice(0, 10)
  const stats = [
    ['当前自动跟踪', (watches.shadow ?? 0) + (watches.active ?? 0), `草稿 ${watches.draft ?? 0} · 暂停 ${watches.paused ?? 0}`],
    ['逾期超过 5 分钟', current.overdue_by_5m, `调度配置已${runtime.scheduler_configured ? '开启' : '关闭'}`],
    ['有效观察', observations.count, `定时触发 ${observations.trigger.scheduled ?? 0} 条`],
    ['诊断报告', reports.length, '每次运行取最新一份'],
  ] as const
  return (
    <div className="space-y-3">
      <p className="text-xs leading-5 tabular-nums text-dim">
        UTC <span className="whitespace-nowrap">{startDay}{end.slice(10)}</span> 至 <span className="whitespace-nowrap">{end}</span>（含起止时刻）
      </p>
      <dl className="grid grid-cols-2 gap-3 rounded-lg border bg-bg p-3 text-xs text-dim sm:grid-cols-4">
        {stats.map(([label, count, note]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd className="my-0.5 text-lg font-semibold tabular-nums text-fg">{count}</dd>
            <dd>{note}</dd>
          </div>
        ))}
      </dl>
      <div className="space-y-1 text-xs leading-5 text-dim">
        <p>任务与调度按导出时点统计，配置不能证明调度进程存活。观察与报告分开统计，同一记录可能涉及多个问题。</p>
        <p>按观察时间取最近 1,000 条有效观察，排除回放和已替代记录。按工件创建时间取最近 20 份报告，可能包含手动检查或重评，不能据此推断定时执行情况。</p>
        {(observations.truncated || data.reports_truncated) && (
          <p className="font-medium text-[var(--warn)]">
            {[observations.truncated && '观察', data.reports_truncated && '报告'].filter(Boolean).join('和')}样本已截断，仅解释已覆盖的部分。可缩短时间范围后重试。
          </p>
        )}
      </div>
      <Findings data={data} />
      <details className="rounded-lg border">
        <summary className="cursor-pointer px-3 py-2 text-xs font-medium">预览完整下载内容</summary>
        <pre className="max-h-56 overflow-auto border-t bg-bg p-3 text-xs" tabIndex={0}>{json}</pre>
      </details>
    </div>
  )
}

type ExportState =
  | { kind: 'closed' | 'loading' }
  | { kind: 'failed'; message: string; denied?: boolean }
  | { kind: 'ready'; data: MonitoringRuntimeSnapshot; json: string }

export function RuntimeSnapshotExport({ loginEnabled }: { loginEnabled: boolean }) {
  const [days, setDays] = useState(7)
  const [state, setState] = useState<ExportState>({ kind: 'closed' })
  const active = useRef<AbortController | null>(null)
  useEffect(() => () => active.current?.abort(), [])

  async function load(n: number) {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    setDays(n)
    setState({ kind: 'loading' })
    try {
      const data = await monitoringApi.runtimeSnapshot(n, controller.signal)
      if (controller.signal.aborted) return
      if (!validSnapshot(data, n)) {
        setState({ kind: 'failed', message: '返回的快照格式或统计范围不匹配。请核对服务版本后重试。' })
        return
      }
      // Freeze one serialization for both actions, even if the instance changes between them.
      setState({ kind: 'ready', data, json: JSON.stringify(data, null, 2) })
    } catch (error) {
      if (controller.signal.aborted) return
      const denied = error instanceof ApiError && [401, 403].includes(error.status)
      setState({ kind: 'failed', denied, message: denied
        ? '需要管理员权限。请确认登录状态和当前角色。'
        : '无法读取运行状态。请检查本机服务是否可用后重试。' })
    }
  }
  function close() {
    active.current?.abort()
    setState({ kind: 'closed' })
    if (state.kind === 'failed' && state.denied) void useAuth.getState().load()
  }
  function download() {
    if (state.kind !== 'ready') return
    const url = URL.createObjectURL(new Blob([state.json], { type: 'application/json;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = `agentlab-monitoring-${state.data.generated_at_utc.slice(0, 19).replace(/:/g, '-')}Z.json`
    document.body.appendChild(link)
    link.click()
    link.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  const loginOff = !loginEnabled || (state.kind === 'ready' && state.data.diagnostics?.login_enabled === false)
  return (
    <>
      <button type="button" className="btn btn-sm" onClick={() => load(days)}>
        <Download size={13} /> 导出运行状态
      </button>
      <Modal open={state.kind !== 'closed'} title="导出运行状态" onClose={close} width={800}
        footer={<div className="flex w-full flex-wrap items-center justify-end gap-2">
          <p className="mr-auto flex basis-full gap-2 text-xs leading-5 text-dim sm:basis-auto">
            <ShieldCheck className="mt-0.5 shrink-0" size={16} />
            仅保存在本机，不自动上传。统计也可能敏感，请在分享前核对内容和授权。
          </p>
          <button type="button" className="btn btn-sm" onClick={close}>关闭</button>
          <button type="button" className="btn btn-sm btn-primary" disabled={state.kind !== 'ready'} onClick={download}>
            <Download size={14} /> 下载 JSON
          </button>
        </div>}
      >
        <div className="space-y-3 text-sm text-fg">
          {loginOff && (
            <p className="flex gap-2 rounded-lg border p-2 text-xs leading-5"
              style={{ background: 'color-mix(in srgb, var(--warn) 10%, transparent)' }}>
              <ShieldAlert size={16} className="mt-0.5 shrink-0 text-[var(--warn)]" />
              未开启登录，任何能访问此实例的人都可以查看全实例统计。建议仅在本机访问。
            </p>
          )}
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-medium">全实例 · 所有工作区</span>
            <div className="flex flex-wrap gap-1" role="group" aria-label="观察和诊断范围">
              {[1, 7, 30].map(n => (
                <button key={n} type="button" className={`btn btn-sm ${days === n ? 'btn-primary' : 'btn-ghost'}`}
                  aria-pressed={days === n} onClick={() => { if (n !== days) void load(n) }}>
                  近 {n} 天
                </button>
              ))}
              <button type="button" className="btn btn-sm" onClick={() => load(days)} disabled={state.kind === 'loading'}>
                <RefreshCw size={13} /> 刷新状态
              </button>
            </div>
          </div>
          {state.kind === 'failed' && (
            <div role="alert" className="flex items-center justify-between gap-3 rounded-lg border p-3">
              <span>{state.message}</span>
              <button type="button" className="btn btn-sm" onClick={() => load(days)}>重试</button>
            </div>
          )}
          {state.kind === 'loading' && <p role="status" className="py-5 text-center text-dim">正在读取运行状态…</p>}
          {state.kind === 'ready' && <Preview data={state.data} json={state.json} />}
        </div>
      </Modal>
    </>
  )
}
