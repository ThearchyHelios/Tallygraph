import { useEffect, useState } from 'react'
import { Download, ShieldCheck } from 'lucide-react'
import { monitoringApi, type MonitoringRuntimeSnapshot } from '../../api/monitoring'
import { Modal } from '../../components/ui'

export function RuntimeSnapshotExport() {
  const [open, setOpen] = useState(false)
  const [days, setDays] = useState(7)
  const [refresh, setRefresh] = useState(0)
  const [snapshot, setSnapshot] = useState<MonitoringRuntimeSnapshot | null>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if (!open) return
    let cancelled = false
    monitoringApi.runtimeSnapshot(days).then((data) => {
      if (cancelled) return
      if (data?.format !== 'agentlab.monitoring.v1' || data.window_days !== days) setFailed(true)
      else setSnapshot(data)
    }).catch(() => { if (!cancelled) setFailed(true) })
    return () => { cancelled = true }
  }, [open, days, refresh])

  function reset() {
    setSnapshot(null)
    setFailed(false)
  }
  function close() {
    reset()
    setOpen(false)
  }
  // The preview and the download use the same response, even if a watch runs in between.
  const json = snapshot ? JSON.stringify(snapshot, null, 2) : ''
  function download() {
    if (!snapshot) return
    const url = URL.createObjectURL(new Blob([json], { type: 'application/json;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = `agentlab-monitoring-${snapshot.generated_at_utc.slice(0, 19).replace(/:/g, '-') }Z.json`
    document.body.appendChild(link)
    link.click()
    link.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  return (
    <>
      <button type="button" className="btn btn-sm" onClick={() => setOpen(true)}>
        <Download size={13} /> 导出运行状态
      </button>
      <Modal open={open} title="导出运行状态" onClose={close} width={640}
        footer={<>
          <button type="button" className="btn btn-sm" onClick={close}>关闭</button>
          <button type="button" className="btn btn-sm btn-primary" disabled={!snapshot} onClick={download}>
            <Download size={14} /> 下载 JSON
          </button>
        </>}
      >
        <div className="space-y-4 text-sm text-fg">
          <p className="text-xs leading-5 text-dim">
            包含本实例所有工作区的当前建模和监控统计，以及所选时间内最近 1,000 条有效观察和 20 份诊断摘要。排除回放和已被替代的观察。
          </p>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-medium">观察和诊断范围</span>
            <div className="flex gap-1" role="group" aria-label="观察和诊断范围">
              {[1, 7, 30].map((n) => (
                <button key={n} type="button" className={`btn btn-sm ${days === n ? 'btn-primary' : 'btn-ghost'}`}
                  aria-pressed={days === n} onClick={() => { if (n !== days) { reset(); setDays(n) } }}>
                  近 {n} 天
                </button>
              ))}
            </div>
          </div>
          <div aria-live="polite">
            {failed ? (
              <div className="flex items-center justify-between gap-3 rounded-lg border p-3">
                <span>无法读取状态，请检查服务版本和管理员权限。</span>
                <button type="button" className="btn btn-sm" onClick={() => { reset(); setRefresh((n) => n + 1) }}>重试</button>
              </div>
            ) : !snapshot ? <p className="py-5 text-center text-dim">正在读取运行状态…</p> : (
              <div className="space-y-3">
                <dl className="grid grid-cols-2 gap-3 rounded-lg border bg-bg p-3 sm:grid-cols-4">
                  {[
                    ['监控任务', Object.values(snapshot.current.watches).reduce((a, b) => a + b, 0)],
                    ['有效观察', snapshot.observations.count],
                    ['诊断失败', snapshot.observations.diagnosis.failed ?? 0],
                    ['诊断摘要', snapshot.recent_reports.length],
                  ].map(([label, count]) => (
                    <div key={label}><dt className="text-xs text-dim">{label}</dt>
                      <dd className="mt-1 text-lg font-semibold tabular-nums">{count}</dd></div>
                  ))}
                </dl>
                <p className="text-xs text-dim">
                  调度配置已{snapshot.runtime.scheduler_configured ? '开启' : '关闭'} · 超时未调度 {snapshot.current.overdue_by_5m} 项（超过 5 分钟）
                  {(snapshot.observations.truncated || snapshot.reports_truncated) && ' · 已达到采样上限'}
                </p>
                <details className="rounded-lg border">
                  <summary className="cursor-pointer px-3 py-2 text-xs font-medium">预览完整下载内容</summary>
                  <pre className="max-h-56 overflow-auto border-t bg-bg p-3 text-xs" tabIndex={0}>{json}</pre>
                </details>
              </div>
            )}
          </div>
          <p className="flex gap-2 text-xs leading-5 text-dim">
            <ShieldCheck className="mt-0.5 shrink-0" size={16} />
            文件保存在本机，不自动上传。仅含版本指纹、统计和状态码，不含业务名称、指标值、工单、SQL、凭据或原始日志。分享前请按现场规定检查内容。
          </p>
        </div>
      </Modal>
    </>
  )
}
