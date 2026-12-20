/**
 * 确定性小范围试点实验设计器（Wave F3：计算试点样本量、周期、早停规则并回填升级为受控证据）。
 */
import { useMemo, useState } from 'react'
import { CheckCircle2, FlaskConical, Play } from 'lucide-react'
import { api } from '../../api/client'
import type { PilotDesignResult, Worksheet, WorksheetPayload } from '../../api/decisions'
import { Spinner, toast } from '../../components/ui'

export function PilotExperimentCard({
  worksheet,
  onPilotCompleted,
}: {
  worksheet: Worksheet
  onPilotCompleted: (payload: WorksheetPayload) => void
}) {
  const candidates = useMemo(
    () =>
      (worksheet.parameters ?? []).filter(
        (p) =>
          p.evidence_grade === 'statistical_correlation' ||
          p.evidence_grade === 'explicit_assumption' ||
          p.provenance === 'assumption',
      ),
    [worksheet.parameters],
  )

  const [selectedKey, setSelectedKey] = useState<string>(candidates[0]?.key ?? '')
  const selectedParam = candidates.find((p) => p.key === selectedKey) ?? candidates[0]

  const isPropDefault = selectedParam ? selectedParam.value > 0 && selectedParam.value < 1 : true
  const [metricKind, setMetricKind] = useState<'proportion' | 'mean'>(isPropDefault ? 'proportion' : 'mean')
  const [baselineInput, setBaselineInput] = useState<string>(
    selectedParam ? String(isPropDefault ? Math.max(0.01, Math.min(0.9, selectedParam.value)) : selectedParam.value) : '0.1',
  )
  const [mdeInput, setMdeInput] = useState<string>(isPropDefault ? '0.02' : '5')
  const [dailyTrafficInput, setDailyTrafficInput] = useState<string>('500')
  const [designing, setDesigning] = useState(false)
  const [plan, setPlan] = useState<PilotDesignResult | null>(null)

  // 回填试点结果状态
  const [observedInput, setObservedInput] = useState<string>('')
  const [sampleSizeInput, setSampleSizeInput] = useState<string>('')
  const [notesInput, setNotesInput] = useState<string>('')
  const [completing, setCompleting] = useState(false)

  if (candidates.length === 0) return null

  const handleSelectParam = (key: string) => {
    setSelectedKey(key)
    setPlan(null)
    const found = candidates.find((p) => p.key === key)
    if (found) {
      const prop = found.value > 0 && found.value < 1
      setMetricKind(prop ? 'proportion' : 'mean')
      setBaselineInput(String(found.value))
      setMdeInput(prop ? String(Math.max(0.01, Number((found.value * 0.15).toFixed(3)))) : String(Math.max(1, Number((Math.abs(found.value) * 0.1).toFixed(2)))))
    }
  }

  const handleDesign = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!selectedParam) return
    const baseline = Number(baselineInput)
    const mde = Number(mdeInput)
    const daily = Math.max(1, Math.round(Number(dailyTrafficInput) || 500))
    if (!Number.isFinite(baseline) || !Number.isFinite(mde) || mde <= 0) {
      toast.info('请输入有效的基准值和最小可检测变化量')
      return
    }
    setDesigning(true)
    try {
      const res = await api.decisions.pilotDesign(worksheet.worksheet_id, {
        param_key: selectedParam.key,
        param_label: selectedParam.label,
        metric_kind: metricKind,
        baseline_value: baseline,
        mde,
        daily_traffic: daily,
      })
      setPlan(res)
      setObservedInput(String(res.target_value))
      setSampleSizeInput(String(res.total_sample_size))
    } catch (err) {
      toast.error(err)
    } finally {
      setDesigning(false)
    }
  }

  const handleComplete = async () => {
    if (!selectedParam) return
    const obs = Number(observedInput)
    const n = Math.round(Number(sampleSizeInput) || (plan?.total_sample_size ?? 100))
    if (!Number.isFinite(obs) || n < 2) {
      toast.info('请填写有效的试点实测值与总样本量')
      return
    }
    setCompleting(true)
    try {
      const res = await api.decisions.pilotComplete(worksheet.worksheet_id, {
        param_key: selectedParam.key,
        observed_value: obs,
        sample_size: n,
        passed: true,
        notes: notesInput.trim(),
      })
      onPilotCompleted(res)
      setPlan(null)
      toast.ok(`已回填「${selectedParam.label}」试点实测结果，证据等级已升级为受控实验`)
    } catch (err) {
      toast.error(err)
    } finally {
      setCompleting(false)
    }
  }

  return (
    <section className="rounded-lg border bg-panel p-4 space-y-3" data-pilot-experiment-card="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
          <FlaskConical size={14} className="text-[var(--accent)]" aria-hidden />
          <span>小范围试点实验设计器</span>
        </div>
        <span className="text-2xs text-faint">
          针对尚未因果验证的关键假设，用标准统计检验公式计算所需样本量与试点天数
        </span>
      </div>

      <form className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-5" onSubmit={(e) => void handleDesign(e)}>
        <label className="space-y-1 text-2xs">
          <span className="font-medium text-dim">待验证假设参数</span>
          <select
            className="field w-full text-xs"
            value={selectedParam?.key ?? ''}
            onChange={(e) => handleSelectParam(e.target.value)}
            data-pilot-param-select=""
          >
            {candidates.map((p) => (
              <option key={p.key} value={p.key}>
                {p.label}
              </option>
            ))}
          </select>
        </label>

        <label className="space-y-1 text-2xs">
          <span className="font-medium text-dim">指标类型</span>
          <select
            className="field w-full text-xs"
            value={metricKind}
            onChange={(e) => setMetricKind(e.target.value as 'proportion' | 'mean')}
            data-pilot-kind=""
          >
            <option value="proportion">比例类（转化率 / 良率）</option>
            <option value="mean">均值类（客单价 / 工时）</option>
          </select>
        </label>

        <label className="space-y-1 text-2xs">
          <span className="font-medium text-dim">当前基准值</span>
          <input
            type="number"
            step="any"
            className="field tnum w-full text-xs"
            value={baselineInput}
            onChange={(e) => setBaselineInput(e.target.value)}
            data-pilot-baseline=""
          />
        </label>

        <label className="space-y-1 text-2xs">
          <span className="font-medium text-dim">预期最小改善幅度（MDE）</span>
          <input
            type="number"
            step="any"
            className="field tnum w-full text-xs"
            value={mdeInput}
            onChange={(e) => setMdeInput(e.target.value)}
            data-pilot-mde=""
          />
        </label>

        <label className="space-y-1 text-2xs">
          <span className="font-medium text-dim">日均可用样本量</span>
          <div className="flex gap-1.5">
            <input
              type="number"
              min={1}
              step={1}
              className="field tnum w-full text-xs"
              value={dailyTrafficInput}
              onChange={(e) => setDailyTrafficInput(e.target.value)}
              data-pilot-daily=""
            />
            <button
              type="submit"
              className="btn btn-xs btn-primary shrink-0"
              disabled={designing}
              data-pilot-calculate=""
            >
              {designing ? <Spinner size={11} /> : <Play size={11} aria-hidden />} 计算
            </button>
          </div>
        </label>
      </form>

      {plan && (
        <div className="space-y-2.5 rounded-md border bg-bg p-3 text-2xs" data-pilot-plan-result="">
          <div className="grid gap-2 sm:grid-cols-4">
            <div className="rounded border bg-panel p-2">
              <div className="text-faint">每组所需样本量</div>
              <div className="tnum mt-0.5 text-sm font-semibold text-fg" data-pilot-per-arm="">
                {plan.sample_size_per_arm.toLocaleString('zh-CN')}
              </div>
            </div>
            <div className="rounded border bg-panel p-2">
              <div className="text-faint">总样本量（{plan.recommended_split}）</div>
              <div className="tnum mt-0.5 text-sm font-semibold text-fg" data-pilot-total="">
                {plan.total_sample_size.toLocaleString('zh-CN')}
              </div>
            </div>
            <div className="rounded border bg-panel p-2">
              <div className="text-faint">预计试点周期</div>
              <div className="tnum mt-0.5 text-sm font-semibold text-[var(--accent)]" data-pilot-days="">
                {plan.estimated_days} 天
              </div>
            </div>
            <div className="rounded border bg-panel p-2">
              <div className="text-faint">统计检验设置</div>
              <div className="mt-0.5 text-xs font-medium text-fg">
                α={plan.alpha} · 效能 {Math.round(plan.power * 100)}%
              </div>
            </div>
          </div>

          <div className="space-y-1 text-dim">
            <div>
              <strong className="text-fg">成功判定标准：</strong>
              {plan.success_criterion}
            </div>
            <div className="text-faint">{plan.formula_note}</div>
            <ul className="space-y-0.5 pt-1">
              {plan.stop_rules.map((r, i) => (
                <li key={i}>· {r}</li>
              ))}
            </ul>
          </div>

          <div className="flex flex-wrap items-end gap-2 border-t pt-2.5">
            <label className="space-y-0.5">
              <span className="text-faint">试点实测值</span>
              <input
                type="number"
                step="any"
                className="field tnum block w-28 py-1 text-xs"
                value={observedInput}
                onChange={(e) => setObservedInput(e.target.value)}
                data-pilot-observed=""
              />
            </label>
            <label className="space-y-0.5">
              <span className="text-faint">实际总样本量</span>
              <input
                type="number"
                min={2}
                className="field tnum block w-28 py-1 text-xs"
                value={sampleSizeInput}
                onChange={(e) => setSampleSizeInput(e.target.value)}
                data-pilot-actual-n=""
              />
            </label>
            <label className="flex-1 space-y-0.5">
              <span className="text-faint">试点复盘备注（选填）</span>
              <input
                type="text"
                className="field block w-full py-1 text-xs"
                placeholder="如：华东 3 家门店试点 14 天达成目标"
                value={notesInput}
                onChange={(e) => setNotesInput(e.target.value)}
              />
            </label>
            <button
              type="button"
              className="btn btn-xs btn-primary shrink-0"
              disabled={completing}
              onClick={() => void handleComplete()}
              data-pilot-complete=""
            >
              {completing ? <Spinner size={11} /> : <CheckCircle2 size={11} aria-hidden />} 回填试点结果并升级证据
            </button>
          </div>
        </div>
      )}
    </section>
  )
}
