/**
 * 路径 B：受管决策详情页（/decisions/:decisionId）。
 *
 * 严格遵循单点审批与证据闭环原则：
 * - 展示状态、推荐结论、候选方案权衡对比表、缺数清单或拒答理由；
 * - 蒙特卡洛风险压测仅在模型显式声明并实际执行时（mc_trials > 0）展示；
 * - 审批操作不在此页直接落地：点击「提交待办收件箱审批」创建待办后，引导前往 `/apps/inbox/:taskId` 完成签批；
 * - 审批通过后开放 Stage 7 实际业务结果回填与偏差报告（Decision Drift）。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Clock,
  Download,
  ExternalLink,
  FileCheck2,
  Inbox,
  Scale,
  Send,
  ShieldCheck,
  XCircle,
} from 'lucide-react'
import { api } from '../../api/client'
import type {
  DecisionOutput,
  DecisionRecord,
  DriftReport,
  OverrideReasonCode,
} from '../../api/decisions'
import { PageHeader, Spinner, toast } from '../../components/ui'
import { DecisionConclusionCard } from '../../decision/components/DecisionConclusionCard'
import { DecisionExecutionCard } from '../../decision/components/DecisionExecutionCard'
import { OptionCompareTable } from '../../decision/components/OptionCompareTable'
import { ScheduleGanttView } from '../../decision/components/ScheduleGanttView'
import {
  APPROVAL_STATUS_META,
  AUTONOMY_META,
  CAUSAL_GRADE_LABEL,
  DECISION_STATUS_META,
  OVERRIDE_REASONS,
  formatDecisionMetric,
  formatOptionName,
  formatTtlCountdown,
  resolveMetricSpecs,
} from '../../decision/components/format'
import { formatDateTime } from '../../lib/format'

export function DecisionDetail() {
  const { decisionId } = useParams<{ decisionId: string }>()
  const [record, setRecord] = useState<DecisionRecord | null>(null)
  const [loading, setLoading] = useState(true)

  // 提交审批表单状态
  const [selectedOption, setSelectedOption] = useState<string>('')
  const [overrideCode, setOverrideCode] = useState<OverrideReasonCode | ''>('')
  const [overrideNote, setOverrideNote] = useState('')
  const [submittingApproval, setSubmittingApproval] = useState(false)

  // Stage 7 结果回填表单状态
  const [actualInputs, setActualInputs] = useState<Record<string, string>>({})
  const [outcomeNotes, setOutcomeNotes] = useState('')
  const [recordingOutcome, setRecordingOutcome] = useState(false)

  // 证据封存校验
  const [verifying, setVerifying] = useState(false)
  const [verifyMsg, setVerifyMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [downloading, setDownloading] = useState(false)

  const loadRecord = useCallback(async () => {
    if (!decisionId) return
    setLoading(true)
    try {
      const rec = await api.decisions.get(decisionId)
      setRecord(rec)
      const out = rec.output
      const defaultOpt = rec.chosen_option_id || out?.recommended_option_id || out?.baseline_option_id || ''
      setSelectedOption(defaultOpt)
      const chosen = out?.options?.find((o) => o.option_id === defaultOpt)
      if (chosen) {
        const initActual: Record<string, string> = {}
        for (const [k, v] of Object.entries(chosen.projected_metrics ?? {})) {
          const savedActual = rec.outcome?.actual_metrics?.[k]
          initActual[k] = savedActual != null ? String(savedActual) : String(v)
        }
        setActualInputs(initActual)
      }
    } catch (err) {
      toast.error(err)
    } finally {
      setLoading(false)
    }
  }, [decisionId])

  useEffect(() => {
    void loadRecord()
  }, [loadRecord])

  const output: DecisionOutput | null = record?.output ?? null
  const metricSpecs = useMemo(() => (output ? resolveMetricSpecs(output) : []), [output])

  if (loading) {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-sm text-dim">
        <Spinner /> 正在载入受管决策详情…
      </div>
    )
  }

  if (!record || !output) {
    return (
      <div className="p-6 space-y-3">
        <div className="text-sm text-fg">未找到该受管决策记录。</div>
        <Link to="/decisions" className="btn btn-sm">
          <ArrowLeft size={12} /> 返回决策主页
        </Link>
      </div>
    )
  }

  const statusMeta = DECISION_STATUS_META[output.status] ?? DECISION_STATUS_META.RECOMMENDED
  const autoMeta = AUTONOMY_META[output.autonomy_level] ?? AUTONOMY_META.L2
  const approvalStatus = (record.approval_status || 'not_submitted') as keyof typeof APPROVAL_STATUS_META
  const approvalMeta = APPROVAL_STATUS_META[approvalStatus] ?? APPROVAL_STATUS_META.not_submitted
  const ttl = formatTtlCountdown(output.valid_until)
  const isExampleData = output.data_basis === 'example' || (output.example_fact_keys?.length ?? 0) > 0
  const canSubmitApproval =
    output.status === 'RECOMMENDED' &&
    output.autonomy_level !== 'L1' &&
    !isExampleData &&
    approvalStatus === 'not_submitted'
  const isOverride = Boolean(
    selectedOption && output.recommended_option_id && selectedOption !== output.recommended_option_id,
  )
  const hasSim = Boolean(output.simulation_summary && (output.simulation_summary.mc_trials ?? 0) > 0)
  const driftReport: DriftReport | null = record.drift_report ?? record.outcome?.drift_report ?? null

  const handleSubmitApproval = async () => {
    if (!decisionId || !selectedOption) return
    if (isOverride && !overrideCode) {
      toast.info('改选非系统推荐方案必须选择改选原因')
      return
    }
    setSubmittingApproval(true)
    try {
      const res = await api.decisions.submitApproval(decisionId, {
        option_id: selectedOption,
        ...(isOverride && overrideCode ? { override_reason_code: overrideCode } : {}),
        override_reason_note: overrideNote.trim(),
      })
      toast.ok(res.summary || '已提交待办收件箱审批')
      await loadRecord()
    } catch (err) {
      toast.error(err)
    } finally {
      setSubmittingApproval(false)
    }
  }

  const handleRecordOutcome = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!decisionId) return
    const parsed: Record<string, number> = {}
    for (const [k, raw] of Object.entries(actualInputs)) {
      const n = Number(raw)
      if (raw.trim() !== '' && Number.isFinite(n)) parsed[k] = n
    }
    if (Object.keys(parsed).length === 0) {
      toast.info('请至少填写一项实际观测指标')
      return
    }
    setRecordingOutcome(true)
    try {
      const res = await api.decisions.recordOutcome(decisionId, {
        actual_metrics: parsed,
        notes: outcomeNotes.trim(),
      })
      setRecord(res.decision)
      toast.ok('已记录实际业务结果并生成偏差报告')
    } catch (err) {
      toast.error(err)
    } finally {
      setRecordingOutcome(false)
    }
  }

  const handleVerifyProof = async () => {
    if (!output.run_id) return
    setVerifying(true)
    setVerifyMsg(null)
    try {
      const res = await api.harness.verifyRun(output.run_id)
      setVerifyMsg({
        ok: Boolean(res.ok),
        text: res.ok
          ? `哈希封存核验通过（工件 ${res.artifacts_total ?? 0} 份完整）`
          : '封存校验发现异常，请下载证明包核查',
      })
    } catch (err) {
      toast.error(err)
    } finally {
      setVerifying(false)
    }
  }

  const handleDownloadProof = async () => {
    if (!output.run_id) return
    setDownloading(true)
    try {
      const { blob, name } = await api.harness.downloadRunProof(output.run_id)
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = name || `decision-proof-${output.decision_id}.json`
      a.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      toast.ok('已下载防篡改证明包')
    } catch (err) {
      toast.error(err)
    } finally {
      setDownloading(false)
    }
  }

  const inboxHref = record.approval_task_id
    ? `/apps/inbox/${encodeURIComponent(record.approval_task_id)}`
    : '/apps?tab=inbox'

  return (
    <div className="flex h-full flex-col" data-decision-detail={record.decision_id}>
      <PageHeader
        icon={<Scale size={14} />}
        title={record.trigger_event || record.model_id || '决策分析报告'}
        subtitle={output.method_used?.method_id ? `依据模型：${output.method_used.method_id.split('@')[0]}` : '受管决策分析'}
        actions={
          <Link to="/decisions" className="btn btn-xs btn-ghost">
            <ArrowLeft size={12} aria-hidden /> 返回主页
          </Link>
        }
      />

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-5xl space-y-4 p-4">
          {/* 顶部状态摘要（哈希摘要收进下方审计详情） */}
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-panel px-3.5 py-2.5 text-2xs">
            <div className="flex flex-wrap items-center gap-1.5">
              <span
                className="rounded px-2 py-0.5 font-semibold"
                style={{ color: statusMeta.color, background: statusMeta.bg }}
                data-decision-status={output.status}
              >
                {statusMeta.label}
              </span>
              <span
                className="rounded px-2 py-0.5 font-medium"
                style={{ color: approvalMeta.color, background: approvalMeta.bg }}
                data-decision-approval-status={approvalStatus}
              >
                {approvalMeta.label}
              </span>
              <span className="chip" title={`治理级别：${output.autonomy_level}`}>{autoMeta.label}</span>
              <span
                className="inline-flex items-center gap-1 rounded px-2 py-0.5"
                style={{
                  color: ttl.expired ? 'var(--st-failed)' : 'var(--text-dim)',
                  background: ttl.expired ? 'var(--st-failed-soft)' : 'var(--bg-elev)',
                }}
              >
                <Clock size={11} aria-hidden /> {ttl.text}
              </span>
            </div>
          </div>

          {/* 顶部确定性结论卡 */}
          <DecisionConclusionCard output={output} />

          {/* 示例数据水印横幅：使用未确认示例值时强制只读禁批 */}
          {isExampleData && (
            <section
              className="rounded-lg border-2 border-dashed p-3.5 text-xs space-y-1"
              style={{
                borderColor: 'var(--st-waiting)',
                background: 'var(--st-waiting-soft)',
              }}
              data-decision-example-watermark=""
            >
              <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-waiting)' }}>
                <AlertTriangle size={14} aria-hidden /> 示例数据推演，不能提交审批
              </div>
              <div className="text-2xs text-fg leading-relaxed">
                本次评估包含未经实测或人工确认的模型示例值
                {(output.example_fact_keys?.length ?? 0) > 0
                  ? `（${output.example_fact_keys!.slice(0, 6).join('、')}）`
                  : ''}
                ，仅供试算参考，已自动降为只读分析；请替换为真实数据后重新评估。
              </div>
            </section>
          )}

          {/* 自动化等级下调或 L3 护栏核验说明 */}
          {(output.autonomy_downgrade_reason || (output.l3_guardrail_results?.length ?? 0) > 0) && (
            <section
              className="rounded-lg border p-3 text-xs space-y-1.5"
              style={{
                borderColor: output.autonomy_downgrade_reason
                  ? 'color-mix(in srgb, var(--st-waiting) 50%, var(--border))'
                  : 'color-mix(in srgb, var(--st-done) 45%, var(--border))',
                background: output.autonomy_downgrade_reason ? 'var(--st-waiting-soft)' : 'var(--st-done-soft)',
              }}
              data-decision-guardrail-banner=""
            >
              <div className="font-semibold text-fg">
                {output.autonomy_downgrade_reason
                  ? `自动化等级已按治理规则下调：${output.autonomy_downgrade_reason}`
                  : `L3 自动执行护栏全部满足（${output.l3_guardrail_results?.length ?? 0} 条）`}
              </div>
              {(output.l3_guardrail_results?.length ?? 0) > 0 && (
                <ul className="space-y-1 text-2xs">
                  {output.l3_guardrail_results!.map((g, idx) => (
                    <li key={idx} className="flex items-center gap-1.5 text-fg">
                      <span>{g.passed ? '通过' : '未通过'}</span>
                      {g.expression && <code className="mono">{g.expression}</code>}
                      {g.detail && <span className="text-dim">（{g.detail}）</span>}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}

          {/* 相关性证据提醒（非阻塞） */}
          {(output.causal_advisories?.length ?? 0) > 0 && (
            <section
              className="rounded-lg border p-3 text-xs space-y-1"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-waiting) 50%, var(--border))',
                background: 'var(--st-waiting-soft)',
              }}
              data-decision-causal-advisory=""
            >
              <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-waiting)' }}>
                <AlertTriangle size={13} aria-hidden /> 因果证据等级提示
              </div>
              {output.causal_advisories!.map((msg, idx) => (
                <div key={idx} className="text-2xs text-fg">{msg}</div>
              ))}
            </section>
          )}

          {/* 缺数清单或显式拒答卡 */}
          {output.status === 'NEEDS_INPUT' && (
            <section
              className="rounded-lg border p-3.5 space-y-2 text-xs"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
                background: 'var(--st-waiting-soft)',
              }}
              data-decision-missing-inputs=""
            >
              <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-waiting)' }}>
                <AlertTriangle size={14} aria-hidden /> 缺失关键业务事实（系统拒绝编造默认值）
              </div>
              <ul className="space-y-1.5 text-2xs text-fg">
                {output.missing_inputs.map((m, idx) => (
                  <li key={idx} className="rounded border bg-panel p-2">
                    <span className="mono font-semibold">{m.field}</span>：{m.reason}
                    {m.acquisition_hint && <div className="mt-0.5 text-dim">获取方式：{m.acquisition_hint}</div>}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {output.status === 'REFUSED' && (
            <section
              className="rounded-lg border p-3.5 space-y-2 text-xs"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-failed) 45%, var(--border))',
                background: 'var(--st-failed-soft)',
              }}
              data-decision-refused=""
            >
              <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-failed)' }}>
                <XCircle size={14} aria-hidden /> 决策已被显式拒答
              </div>
              <p className="leading-relaxed text-fg">{output.refusal_reason || statusMeta.summary}</p>
            </section>
          )}

          {/* 候选方案对比表 */}
          <section className="space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-xs font-semibold text-fg">候选行动方案与硬约束核验</h2>
              {output.required_approver_role && (
                <span className="text-2xs text-dim">建议审批角色：{output.required_approver_role}</span>
              )}
            </div>
            <OptionCompareTable
              output={output}
              selectedOptionId={selectedOption}
              onSelectOption={setSelectedOption}
              selectable={canSubmitApproval}
            />
          </section>

          {/* 组合排程甘特图（仅当模型返回 schedule_gantt 视图数据时挂载） */}
          <ScheduleGanttView output={output} activeOptionId={selectedOption} />

          {/* 蒙特卡洛风险压测摘要（仅当模型显式声明并运行了压测时展示） */}
          {hasSim && output.simulation_summary && (
            <section className="rounded-lg border bg-panel p-3.5 space-y-2 text-xs" data-decision-simulation="">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-semibold text-fg">
                  模型声明不确定性压测（{output.simulation_summary.mc_trials?.toLocaleString('zh-CN')} 次仿真）
                </span>
                <span className="tnum text-2xs text-faint">
                  耗时 {output.simulation_summary.elapsed_ms} ms
                </span>
              </div>
              {output.simulation_summary.win_probability_by_option && (
                <div className="flex flex-wrap gap-2 text-2xs">
                  {Object.entries(output.simulation_summary.win_probability_by_option).map(([oid, prob]) => {
                    const optObj = output.options.find((o) => o.option_id === oid)
                    return (
                      <span key={oid} className="rounded border bg-bg px-2 py-1 text-fg" title={`方案编号：${oid}`}>
                        <span className="font-semibold">{formatOptionName(optObj, oid)}</span> 胜出概率{' '}
                        <strong className="tnum">{(Number(prob) * 100).toFixed(1)}%</strong>
                      </span>
                    )
                  })}
                </div>
              )}
            </section>
          )}

          {/* 审批与执行联动（审批操作统一在待办收件箱完成） */}
          <section className="rounded-lg border bg-panel p-4 space-y-3" data-decision-approval-section="">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-xs font-semibold text-fg">审批与执行</h2>
              <span className="text-2xs text-faint">{autoMeta.hint}</span>
            </div>

            {isExampleData ? (
              <div className="rounded-md border bg-bg p-2.5 text-2xs text-dim" data-approval-blocked-example="">
                当前决策基于模型示例数据推演，禁止提交审批；请返回评估表单替换为实测数据或手工核对后重新计算。
              </div>
            ) : output.autonomy_level === 'L1' ? (
              <div className="rounded-md border bg-bg p-2.5 text-2xs text-dim">
                当前决策级别为仅供参考，供管理层研判，不发起审批流。
              </div>
            ) : approvalStatus === 'not_submitted' && output.status === 'RECOMMENDED' ? (
              <div className="space-y-3">
                <div className="text-xs text-dim">
                  已选定拟提交方案：
                  <span className="font-semibold text-fg" title={`方案编号：${selectedOption}`}>
                    {formatOptionName(output.options.find((o) => o.option_id === selectedOption), selectedOption || '—')}
                  </span>
                  （如需改选其他可行方案，请在上方对比表勾选）
                </div>

                {isOverride && (
                  <div
                    className="space-y-2 rounded-md border p-2.5 text-2xs"
                    style={{ background: 'var(--st-waiting-soft)' }}
                  >
                    <div className="font-medium" style={{ color: 'var(--st-waiting)' }}>
                      您正在改选非系统推荐方案（
                      {formatOptionName(output.options.find((o) => o.option_id === output.recommended_option_id), output.recommended_option_id)}
                      {' → '}
                      {formatOptionName(output.options.find((o) => o.option_id === selectedOption), selectedOption)}
                      ），必须登记改选原因：
                    </div>
                    <div className="grid gap-2 sm:grid-cols-2">
                      <select
                        className="field text-xs"
                        value={overrideCode}
                        onChange={(e) => setOverrideCode(e.target.value as OverrideReasonCode)}
                        aria-label="改选原因分类"
                      >
                        <option value="">请选择改选原因…</option>
                        {OVERRIDE_REASONS.map((r) => (
                          <option key={r.code} value={r.code}>{r.label}</option>
                        ))}
                      </select>
                      <input
                        type="text"
                        className="field text-xs"
                        placeholder="补充说明（选填）"
                        value={overrideNote}
                        onChange={(e) => setOverrideNote(e.target.value)}
                      />
                    </div>
                  </div>
                )}

                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-2xs text-faint" data-approval-target="">
                    将发送给：
                    {output.approver_groups && output.approver_groups.length > 0
                      ? `${output.approver_groups.join('、')} 用户组`
                      : '管理员组'}
                    （{output.approval_policy === 'all' ? '需全部会签' : '任一人签批即可'}），审批人须在「待办收件箱」核对证据并签批。
                  </span>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={submittingApproval || !selectedOption}
                    onClick={() => void handleSubmitApproval()}
                    data-decision-submit-approval=""
                  >
                    {submittingApproval ? <Spinner size={12} /> : <Send size={12} aria-hidden />}
                    提交待办收件箱审批
                  </button>
                </div>
              </div>
            ) : approvalStatus === 'pending' ? (
              <div
                className="flex flex-wrap items-center justify-between gap-3 rounded-md border p-3 text-xs"
                style={{
                  borderColor: 'color-mix(in srgb, var(--st-waiting) 45%, var(--border))',
                  background: 'var(--st-waiting-soft)',
                }}
                data-decision-approval-pending=""
              >
                <div className="space-y-0.5">
                  <div className="font-semibold text-fg">
                    已提交待办审批（拟采纳方案：
                    {formatOptionName(
                      output.options.find((o) => o.option_id === (record.chosen_option_id || selectedOption)),
                      record.chosen_option_id || selectedOption,
                    )}
                    ）
                  </div>
                  <div className="text-2xs text-dim">
                    审批操作统一在主平台「待办收件箱」完成，签批通过后将自动回到本页开启结果回填。
                  </div>
                </div>
                <Link to={inboxHref} className="btn btn-primary btn-sm" data-decision-inbox-link="">
                  <Inbox size={13} aria-hidden /> 前往待办收件箱审批
                </Link>
              </div>
            ) : approvalStatus === 'approved' ? (
              <div
                className="space-y-1 rounded-md border p-3 text-xs"
                style={{
                  borderColor: 'color-mix(in srgb, var(--st-done) 45%, var(--border))',
                  background: 'var(--st-done-soft)',
                }}
                data-decision-approval-approved=""
              >
                <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-done)' }}>
                  <CheckCircle2 size={14} aria-hidden />
                  已由 {record.approval_resolved_by || '审批人'} 签批采纳「
                  {formatOptionName(
                    output.options.find((o) => o.option_id === record.chosen_option_id),
                    record.chosen_option_id,
                  )}
                  」
                </div>
                <div className="text-2xs text-dim">
                  签批时间：{formatDateTime(record.approval_resolved_at || record.updated_at)}
                  {record.approval_comment ? ` · 审批意见：${record.approval_comment}` : ''}
                </div>
              </div>
            ) : approvalStatus === 'rejected' ? (
              <div className="rounded-md border bg-bg p-3 text-xs text-dim">
                该决策已由 {record.approval_resolved_by || '审批人'} 驳回
                {record.approval_comment ? `：${record.approval_comment}` : '。'}
              </div>
            ) : (
              <div className="text-2xs text-faint">当前状态不满足提交审批条件。</div>
            )}
          </section>

          {/* Stage 6 执行记录与逆序补偿回滚 */}
          <DecisionExecutionCard record={record} onReload={loadRecord} />

          {/* 事后复盘与偏差校准 */}
          {(approvalStatus === 'approved' || record.execution_state === 'auto_executed_l3') && (
            <section className="rounded-lg border bg-panel p-4 space-y-3" data-decision-outcome-section="">
              <div className="flex items-center justify-between">
                <h2 className="text-xs font-semibold text-fg">事后复盘与偏差校准</h2>
                {driftReport && (
                  <span
                    className="rounded px-2 py-0.5 text-2xs font-medium"
                    style={{
                      color: driftReport.drifted ? 'var(--st-waiting)' : 'var(--st-done)',
                      background: driftReport.drifted ? 'var(--st-waiting-soft)' : 'var(--st-done-soft)',
                    }}
                    data-decision-drift-badge=""
                  >
                    {driftReport.drifted
                      ? `存在显著偏差（最大相对偏差 ${(driftReport.max_abs_relative_drift * 100).toFixed(1)}%）`
                      : `符合预期（最大相对偏差 ${(driftReport.max_abs_relative_drift * 100).toFixed(1)}%）`}
                  </span>
                )}
              </div>

              <form className="space-y-3" onSubmit={(e) => void handleRecordOutcome(e)} data-decision-outcome-form="">
                <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                  {Object.keys(actualInputs).map((mk) => {
                    const spec = metricSpecs.find((m) => m.key === mk)
                    return (
                      <label key={mk} className="space-y-1 rounded border bg-bg p-2 text-2xs">
                        <span className="font-medium text-fg">{spec?.label || mk}（实际值）</span>
                        <input
                          type="number"
                          step="any"
                          className="field w-full py-1 text-xs"
                          value={actualInputs[mk] ?? ''}
                          onChange={(e) => setActualInputs((prev) => ({ ...prev, [mk]: e.target.value }))}
                          data-outcome-input={mk}
                        />
                      </label>
                    )
                  })}
                </div>
                <div className="flex flex-col gap-2 sm:flex-row">
                  <input
                    type="text"
                    className="field flex-1 text-xs"
                    placeholder="填写复盘备注或偏差原因（选填）"
                    value={outcomeNotes}
                    onChange={(e) => setOutcomeNotes(e.target.value)}
                  />
                  <button
                    type="submit"
                    className="btn btn-primary btn-sm shrink-0"
                    disabled={recordingOutcome}
                    data-outcome-submit=""
                  >
                    {recordingOutcome ? <Spinner size={12} /> : <CheckCircle2 size={12} aria-hidden />}
                    保存实际结果并计算偏差
                  </button>
                </div>
              </form>

              {driftReport && (
                <div className="overflow-x-auto rounded border bg-bg text-2xs">
                  <table className="w-full text-left">
                    <thead className="border-b bg-elev text-dim">
                      <tr>
                        <th className="px-2.5 py-1.5">指标</th>
                        <th className="px-2.5 py-1.5 text-right">事前预测</th>
                        <th className="px-2.5 py-1.5 text-right">事后实测</th>
                        <th className="px-2.5 py-1.5 text-right">相对偏差</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y">
                      {Object.entries(driftReport.metric_drifts).map(([mk, d]) => {
                        const spec = metricSpecs.find((m) => m.key === mk)
                        return (
                          <tr key={mk}>
                            <td className="px-2.5 py-1.5 font-medium text-fg">{spec?.label || mk}</td>
                            <td className="tnum px-2.5 py-1.5 text-right text-dim">
                              {formatDecisionMetric(d.projected, spec?.format, spec?.unit)}
                            </td>
                            <td className="tnum px-2.5 py-1.5 text-right font-medium text-fg">
                              {formatDecisionMetric(d.actual, spec?.format, spec?.unit)}
                            </td>
                            <td className="tnum px-2.5 py-1.5 text-right text-dim">
                              {d.relative_drift != null ? `${(d.relative_drift * 100).toFixed(1)}%` : '—'}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          )}

          {/* 审计详情（默认折叠：证据溯源、发布前检查、哈希摘要与执行轨迹） */}
          <details className="rounded-lg border bg-panel p-3.5 text-xs" data-decision-evidence-drawer="">
            <summary className="flex cursor-pointer list-none items-center justify-between select-none">
              <span className="inline-flex items-center gap-1.5 font-semibold text-fg">
                <FileCheck2 size={14} className="text-[var(--accent)]" aria-hidden />
                审计详情（{output.evidence_refs.length} 条依据 · 发布前检查与防篡改凭证）
              </span>
              <span className="text-2xs text-faint">点击展开</span>
            </summary>

            <div className="mt-3 space-y-3 border-t pt-3">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-2xs text-faint mono">
                <span>记录编号：{record.decision_id}</span>
                {output.manifest_hash && <span>防篡改摘要：{output.manifest_hash.slice(0, 18)}…</span>}
                <span>治理级别：{output.autonomy_level}</span>
              </div>
              {output.run_id && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-elev px-3 py-2 text-2xs">
                  <div className="space-y-0.5">
                    <div className="font-medium text-fg">防篡改封存凭证（{output.run_id}）</div>
                    {verifyMsg && (
                      <div className={verifyMsg.ok ? 'text-[var(--st-done)]' : 'text-[var(--st-failed)]'}>
                        {verifyMsg.text}
                      </div>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button type="button" className="btn btn-xs" disabled={verifying} onClick={() => void handleVerifyProof()}>
                      {verifying ? <Spinner size={11} /> : <ShieldCheck size={11} aria-hidden />} 核验封存
                    </button>
                    <button type="button" className="btn btn-xs" disabled={downloading} onClick={() => void handleDownloadProof()}>
                      {downloading ? <Spinner size={11} /> : <Download size={11} aria-hidden />} 下载证明包
                    </button>
                    <a
                      href={api.harness.runBundleUrl(output.run_id)}
                      target="_blank"
                      rel="noreferrer"
                      className="btn btn-xs btn-ghost"
                    >
                      <ExternalLink size={11} aria-hidden /> 离线审计页
                    </a>
                  </div>
                </div>
              )}

              <div className="space-y-1.5">
                <div className="text-2xs font-medium text-dim">关键事实与计算口径证据</div>
                {output.evidence_refs.length === 0 ? (
                  <div className="text-2xs text-faint">暂无已绑定的外部事实证据条目。</div>
                ) : (
                  <div className="space-y-1.5">
                    {output.evidence_refs.map((ev, idx) => {
                      const grade = CAUSAL_GRADE_LABEL[ev.causal_grade ?? 'deterministic_formula']
                      return (
                        <div key={idx} className="rounded border bg-bg p-2 text-2xs">
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <span className="font-medium text-fg">{ev.claim}</span>
                            <span className="rounded border px-1.5 py-0.5" style={{ color: grade?.color }}>
                              {grade?.label ?? ev.causal_grade}
                            </span>
                          </div>
                          <div className="mono mt-1 flex flex-wrap gap-x-3 text-faint">
                            <span>来源：{ev.source}</span>
                            <span>截点：{formatDateTime(ev.snapshot_time) || ev.snapshot_time}</span>
                            {ev.formula_or_query && <span>口径：{ev.formula_or_query}</span>}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>

              <div className="grid gap-3 md:grid-cols-2">
                <div className="space-y-1.5">
                  <div className="text-2xs font-medium text-dim">发布前检查（6 项）</div>
                  <ol className="space-y-1">
                    {output.preflight_checks.map((ck) => (
                      <li key={ck.item} className="flex items-start gap-1.5 rounded border bg-bg px-2 py-1.5 text-2xs">
                        {ck.passed ? (
                          <CheckCircle2 size={12} className="mt-0.5 shrink-0 text-[var(--st-done)]" aria-hidden />
                        ) : (
                          <XCircle size={12} className="mt-0.5 shrink-0 text-[var(--st-failed)]" aria-hidden />
                        )}
                        <span className="text-fg">{ck.message}</span>
                      </li>
                    ))}
                  </ol>
                </div>

                <div className="space-y-1.5">
                  <div className="text-2xs font-medium text-dim">七阶段状态机轨迹</div>
                  <ol className="space-y-1">
                    {output.stage_trace.map((st, idx) => (
                      <li key={idx} className="flex items-start justify-between gap-2 rounded border bg-bg px-2 py-1.5 text-2xs">
                        <div className="min-w-0">
                          <div className="font-medium text-fg">第 {st.stage} 阶段 · {st.name}</div>
                          {st.detail && <div className="text-faint">{st.detail}</div>}
                        </div>
                        <span
                          className="shrink-0 rounded px-1.5 py-0.5 font-medium"
                          style={{
                            color: st.status === 'passed' ? 'var(--st-done)' : st.status === 'blocked' ? 'var(--st-failed)' : 'var(--text-faint)',
                            background: st.status === 'passed' ? 'var(--st-done-soft)' : st.status === 'blocked' ? 'var(--st-failed-soft)' : 'var(--st-idle-soft)',
                          }}
                        >
                          {st.status === 'passed' ? '通过' : st.status === 'blocked' ? '拦截' : '跳过'}
                        </span>
                      </li>
                    ))}
                  </ol>
                </div>
              </div>
            </div>
          </details>
        </div>
      </div>
    </div>
  )
}
