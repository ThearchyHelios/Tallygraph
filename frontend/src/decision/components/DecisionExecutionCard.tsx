/**
 * 决策详情页 Stage 6 执行记录与逆序补偿回滚卡片（供 DecisionDetail 复用）。
 */
import { useState } from 'react'
import { CheckCircle2, Play, RotateCcw, ShieldAlert } from 'lucide-react'
import { api } from '../../api/client'
import type { DecisionExecutionReceipt, DecisionExecutionResult, DecisionRecord } from '../../api/decisions'
import { Spinner, confirmDialog, toast } from '../../components/ui'
import { useAtLeast } from '../../store/auth'

const EXEC_STATE_LABEL: Record<string, { label: string; color: string; bg: string }> = {
  approved_and_executed: { label: '已签批并执行', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  approved_and_recorded: { label: '已采纳并落账', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  auto_executed_l3: { label: 'L3 护栏内已自动执行', color: 'var(--st-done)', bg: 'var(--st-done-soft)' },
  rolled_back: { label: '已完成补偿回滚', color: 'var(--text-dim)', bg: 'var(--st-idle-soft)' },
  blocked_stale: { label: '状态漂移已拦截', color: 'var(--st-failed)', bg: 'var(--st-failed-soft)' },
  execution_failed: { label: '执行失败（已补偿）', color: 'var(--st-failed)', bg: 'var(--st-failed-soft)' },
  execution_unknown: { label: '结果未知（禁止重试）', color: 'var(--st-waiting)', bg: 'var(--st-waiting-soft)' },
  rejected: { label: '已驳回', color: 'var(--st-cancelled)', bg: 'var(--st-cancelled-soft)' },
}

const ENV_LABEL: Record<string, string> = {
  ledger_only: '仅落账（不调用外部系统）',
  simulated: '模拟演练',
  live: '外部真实写回',
  prod: '外部真实写回',
  test: '外部测试环境',
}

export function DecisionExecutionCard({
  record,
  onReload,
}: {
  record: DecisionRecord
  onReload: () => Promise<void>
}) {
  const isBuilder = useAtLeast('builder')
  const [busy, setBusy] = useState(false)
  const [rollingBack, setRollingBack] = useState(false)

  const exec = (record.execution ?? null) as DecisionExecutionResult | null
  const execState = String(record.execution_state || exec?.state || '')
  const receipts: DecisionExecutionReceipt[] = Array.isArray(exec?.action_receipts) ? exec.action_receipts : []
  const envMode = record.output?.execution_environment || 'ledger_only'
  const canRollback =
    isBuilder &&
    ['approved_and_executed', 'approved_and_recorded', 'auto_executed_l3', 'execution_failed'].includes(execState) &&
    !exec?.shadow_mode
  const canTriggerManualExec =
    record.approval_status === 'approved' && receipts.length === 0 && execState !== 'rolled_back'

  if (!exec && record.approval_status !== 'approved' && record.autonomy_level !== 'L3') {
    return null
  }

  const meta = EXEC_STATE_LABEL[execState] ?? {
    label: execState ? '执行中' : '等待执行落账',
    color: 'var(--accent)',
    bg: 'var(--st-running-soft)',
  }

  const handleManualExecute = async () => {
    setBusy(true)
    try {
      const res = await api.decisions.execute(record.decision_id, {
        option_id: record.chosen_option_id || record.recommended_option_id || undefined,
        approved: true,
        environment: envMode,
      })
      toast.ok(res.message || '已完成执行落账')
      await onReload()
    } catch (err) {
      toast.error(err)
    } finally {
      setBusy(false)
    }
  }

  const handleRollback = async () => {
    const ok = await confirmDialog({
      title: `确认回滚决策「${record.decision_id}」？`,
      body: '系统将按逆序调用已成功步骤声明的补偿回滚动作，并写入回滚回执台账。',
      confirmLabel: '确认回滚',
      danger: true,
    })
    if (!ok) return
    setRollingBack(true)
    try {
      await api.decisions.rollback(record.decision_id, {
        reason: '构建者发起逆序补偿回滚',
        environment: envMode,
      })
      toast.ok('已完成决策补偿回滚')
      await onReload()
    } catch (err) {
      toast.error(err)
    } finally {
      setRollingBack(false)
    }
  }

  return (
    <section className="rounded-lg border bg-panel p-4 space-y-3" data-decision-execution-card="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-xs font-semibold text-fg">执行记录与幂等回执（Stage 6）</h2>
          <span
            className="rounded px-2 py-0.5 text-2xs font-medium"
            style={{ color: meta.color, background: meta.bg }}
            data-execution-state={execState || 'pending'}
          >
            {meta.label}
          </span>
          <span className="chip">{ENV_LABEL[envMode] ?? envMode}</span>
        </div>
        <div className="flex items-center gap-1.5">
          {canTriggerManualExec && (
            <button
              type="button"
              className="btn btn-xs btn-primary"
              disabled={busy}
              onClick={() => void handleManualExecute()}
              data-decision-execute-now=""
            >
              {busy ? <Spinner size={11} /> : <Play size={11} aria-hidden />} 立即执行落账
            </button>
          )}
          {canRollback && (
            <button
              type="button"
              className="btn btn-xs btn-ghost text-[var(--st-failed)]"
              disabled={rollingBack}
              onClick={() => void handleRollback()}
              data-decision-rollback=""
            >
              {rollingBack ? <Spinner size={11} /> : <RotateCcw size={11} aria-hidden />} 逆序回滚
            </button>
          )}
        </div>
      </div>

      {(exec?.message || exec?.summary) && (
        <div className="flex items-start gap-1.5 rounded-md border bg-bg px-3 py-2 text-2xs text-fg">
          {execState === 'blocked_stale' || execState === 'execution_failed' ? (
            <ShieldAlert size={13} className="mt-0.5 shrink-0 text-[var(--st-failed)]" aria-hidden />
          ) : (
            <CheckCircle2 size={13} className="mt-0.5 shrink-0 text-[var(--st-done)]" aria-hidden />
          )}
          <span>{exec.message || exec.summary}</span>
        </div>
      )}

      {exec?.idempotency_key && (
        <div className="mono text-2xs text-faint">主幂等键：{exec.idempotency_key}</div>
      )}

      {receipts.length > 0 && (
        <div className="space-y-1.5">
          <div className="text-2xs font-medium text-dim">步骤回执明细（{receipts.length} 条）</div>
          <div className="space-y-1.5">
            {receipts.map((rc, idx) => (
              <div
                key={idx}
                className="rounded border bg-bg px-2.5 py-2 text-2xs space-y-1"
                data-execution-receipt={idx}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <span className="mono font-semibold text-fg">{rc.capability}</span>
                    {rc.is_compensation && <span className="chip">补偿回滚</span>}
                    {rc.connector_mode && <span className="chip">{ENV_LABEL[rc.connector_mode] ?? rc.connector_mode}</span>}
                  </div>
                  <span className="mono text-faint">{rc.state}</span>
                </div>
                {rc.summary && <div className="text-dim">{rc.summary}</div>}
                {rc.idempotency_key && (
                  <div className="mono text-[11px] text-faint">幂等键：{rc.idempotency_key}</div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  )
}
