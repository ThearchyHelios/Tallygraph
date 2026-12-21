/**
 * 受管决策模型库与编辑器（/decisions/models，仅构建者/管理员管理）。
 *
 * 统一承载内置标准模型、自定义模型与从工作表升级的草稿模型：
 * - 支持按状态与关键词筛选；
 * - 支持新建、克隆内置模板、结构化编辑或高级 JSON 编辑；
 * - 发布前强制执行黄金样例回归校验（`PUT /api/decision-models/:id/publish`）。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import {
  ArrowLeft,
  CheckCircle2,
  Copy,
  Layers,
  Pencil,
  Play,
  Plus,
  Rocket,
  Save,
  Trash2,
  X,
} from 'lucide-react'
import { api } from '../../api/client'
import type { ContextMetricItem, DecisionModel, FactDef } from '../../api/decisions'
import { EmptyState, PageHeader, Spinner, confirmDialog, toast } from '../../components/ui'
import { ModelFactsBindingEditor } from '../../decision/components/ModelFactsBindingEditor'
import { ModelPerformanceTab } from '../../decision/components/ModelPerformanceTab'

function makeBlankModel(): Partial<DecisionModel> {
  return {
    model_id: `custom-model-${Date.now().toString(36).slice(-4)}`,
    version: '1.0.0',
    title: '新建受管决策模型',
    description: '请补充业务决策目标、硬约束与确定性计算公式',
    industry: '企业自定义',
    decision_domain: 'custom.scenario',
    status: 'draft',
    compute: 'formula',
    execution_engine: 'deterministic_ast_formula',
    facts: [
      { key: 'baseline_revenue', label: '基准周期营收', unit: '元', default: 1000000, required: true, value_type: 'number' },
      { key: 'gross_margin_rate', label: '毛利率', unit: '%', default: 0.35, required: true, is_percent: true, value_type: 'percent' },
      { key: 'budget_cny', label: '全量行动预算', unit: '元', default: 80000, required: true, value_type: 'number' },
    ],
    options: [
      { option_id: 'OPT-1', summary: '全量投入方案', is_baseline: false, levers: { uplift_pct: 0.18, spend_ratio: 1.0 }, trade_offs: ['投入敞口最大'] },
      { option_id: 'OPT-2', summary: '维持现状（基线方案）', is_baseline: true, levers: { uplift_pct: 0.0, spend_ratio: 0.0 }, trade_offs: ['零新增投入'] },
    ],
    formulas: {
      incremental_revenue_cny: 'baseline_revenue * uplift_pct',
      action_spend_cny: 'budget_cny * spend_ratio',
      net_value_cny: 'incremental_revenue_cny * gross_margin_rate - action_spend_cny',
    },
    ui_metrics: [
      { key: 'net_value_cny', label: '预计净贡献', unit: '元', format: 'currency_cny', direction: 'maximize' },
      { key: 'action_spend_cny', label: '行动预算', unit: '元', format: 'currency_cny', direction: 'minimize' },
    ],
    objectives: [{ name: 'net_value_cny', direction: 'maximize', weight: 1.0 }],
    hard_constraints: ['net_value_cny >= 0'],
    policy: {},
    policy_defs: [],
    approver_role: '业务负责人审批',
    approver_groups: [],
    approval_policy: 'any',
    default_autonomy: 'L2',
    max_autonomy: 'L2',
    execution_environment: 'ledger_only',
    l3_guardrails: [],
    golden_cases: [
      {
        case_id: 'golden-001',
        facts: { baseline_revenue: 1000000, gross_margin_rate: 0.35, budget_cny: 80000 },
        expected_status: 'RECOMMENDED',
        expected_recommended: 'OPT-2',
      },
    ],
    source: 'custom',
  }
}

export function ModelLibrary() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const [models, setModels] = useState<DecisionModel[]>([])
  const [catalogMetrics, setCatalogMetrics] = useState<ContextMetricItem[]>([])
  const [loading, setLoading] = useState(true)
  const [statusFilter, setStatusFilter] = useState<'all' | 'published' | 'draft'>('all')
  const [activeTab, setActiveTab] = useState<'models' | 'performance'>('models')
  const [query, setQuery] = useState('')

  // 编辑器状态
  const [editing, setEditing] = useState<{ mode: 'create' | 'edit'; modelId: string } | null>(null)
  const [title, setTitle] = useState('')
  const [modelIdInput, setModelIdInput] = useState('')
  const [industry, setIndustry] = useState('')
  const [approverRole, setApproverRole] = useState('')
  const [approverGroupsText, setApproverGroupsText] = useState('')
  const [approvalPolicy, setApprovalPolicy] = useState<'any' | 'all'>('any')
  const [maxAutonomy, setMaxAutonomy] = useState<'L1' | 'L2' | 'L3'>('L2')
  const [executionEnv, setExecutionEnv] = useState<'ledger_only' | 'simulated' | 'live'>('ledger_only')
  const [defaultReviewDays, setDefaultReviewDays] = useState('30')
  const [l3GuardrailsText, setL3GuardrailsText] = useState('')
  const [description, setDescription] = useState('')
  const [constraintsText, setConstraintsText] = useState('')
  const [editingFacts, setEditingFacts] = useState<FactDef[]>([])
  const [jsonText, setJsonText] = useState('')
  const [jsonMode, setJsonMode] = useState(false)
  const [saving, setSaving] = useState(false)
  const [publishingId, setPublishingId] = useState<string | null>(null)
  const [goldenReport, setGoldenReport] = useState<{ modelId: string; items: Array<Record<string, unknown>> } | null>(null)

  const loadModels = useCallback(async () => {
    setLoading(true)
    try {
      const [res, ctx] = await Promise.all([api.decisions.listModels(), api.decisions.context().catch(() => null)])
      setModels(res.models ?? [])
      if (ctx?.metrics) setCatalogMetrics(ctx.metrics)
    } catch (err) {
      toast.error(err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadModels()
  }, [loadModels])

  const openEditor = useCallback((m: Partial<DecisionModel>, mode: 'create' | 'edit') => {
    setEditing({ mode, modelId: m.model_id || '' })
    setModelIdInput(m.model_id || '')
    setTitle(m.title || '')
    setIndustry(m.industry || '企业自定义')
    setApproverRole(m.approver_role || '业务负责人审批')
    setApproverGroupsText((m.approver_groups ?? []).join(', '))
    setApprovalPolicy(m.approval_policy === 'all' ? 'all' : 'any')
    const rawMax = m.max_autonomy ?? m.default_autonomy ?? 'L2'
    setMaxAutonomy(rawMax === 'L1' || rawMax === 'L3' ? rawMax : 'L2')
    const rawEnv = m.execution_environment ?? 'ledger_only'
    setExecutionEnv(rawEnv === 'simulated' || rawEnv === 'live' ? rawEnv : 'ledger_only')
    setDefaultReviewDays(String(m.default_review_days ?? 30))
    setL3GuardrailsText((m.l3_guardrails ?? []).join('\n'))
    setDescription(m.description || '')
    setConstraintsText((m.hard_constraints ?? []).join('\n'))
    setEditingFacts(Array.isArray(m.facts) ? m.facts.map((f) => ({ ...f })) : [])
    setJsonText(JSON.stringify(m, null, 2))
    setJsonMode(false)
  }, [])

  // 支持工作表升级后经 ?edit=model_id 直达编辑器
  useEffect(() => {
    const editId = searchParams.get('edit')
    if (editId && models.length > 0 && !editing) {
      const found = models.find((m) => m.model_id === editId)
      if (found) openEditor(found, found.source === 'builtin' ? 'create' : 'edit')
    }
  }, [editing, models, openEditor, searchParams])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return models.filter((m) => {
      if (statusFilter !== 'all' && m.status !== statusFilter) return false
      if (!q) return true
      return (
        m.title.toLowerCase().includes(q) ||
        m.model_id.toLowerCase().includes(q) ||
        m.industry.toLowerCase().includes(q) ||
        m.description.toLowerCase().includes(q)
      )
    })
  }, [models, query, statusFilter])

  const handleSaveEditor = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!editing) return
    setSaving(true)
    try {
      let payload: Partial<DecisionModel>
      try {
        payload = JSON.parse(jsonText) as Partial<DecisionModel>
      } catch {
        toast.info('高级 JSON 语法无效，请检查后重试')
        setSaving(false)
        return
      }
      if (!jsonMode) {
        const parsedGroups = approverGroupsText
          .split(/[,，、\n]/)
          .map((s) => s.trim())
          .filter(Boolean)
        const parsedGuardrails = l3GuardrailsText
          .split('\n')
          .map((s) => s.trim())
          .filter(Boolean)
        payload = {
          ...payload,
          model_id: modelIdInput.trim(),
          title: title.trim(),
          industry: industry.trim() || '企业自定义',
          approver_role: approverRole.trim() || '业务负责人审批',
          approver_groups: parsedGroups,
          approval_policy: approvalPolicy,
          max_autonomy: maxAutonomy,
          execution_environment: executionEnv,
          default_review_days: Math.max(1, Math.min(365, Math.round(Number(defaultReviewDays) || 30))),
          l3_guardrails: parsedGuardrails,
          description: description.trim(),
          facts: editingFacts,
          hard_constraints: constraintsText
            .split('\n')
            .map((s) => s.trim())
            .filter(Boolean),
        }
      }
      if (editing.mode === 'create') {
        const res = await api.decisions.createModel(payload)
        toast.ok(`已创建受管模型「${res.model.title}」`)
      } else {
        const res = await api.decisions.updateModel(editing.modelId, payload)
        toast.ok(`已更新受管模型「${res.model.title}」`)
      }
      setEditing(null)
      if (searchParams.has('edit')) {
        const next = new URLSearchParams(searchParams)
        next.delete('edit')
        setSearchParams(next, { replace: true })
      }
      await loadModels()
    } catch (err) {
      toast.error(err)
    } finally {
      setSaving(false)
    }
  }

  const handlePublish = async (m: DecisionModel) => {
    setPublishingId(m.model_id)
    setGoldenReport(null)
    try {
      const res = await api.decisions.publishModel(m.model_id)
      setGoldenReport({ modelId: m.model_id, items: res.golden_verification ?? [] })
      toast.ok(`模型「${res.model.title}」v${res.model.version} 已通过黄金样例校验并发布`)
      await loadModels()
    } catch (err) {
      toast.error(err)
    } finally {
      setPublishingId(null)
    }
  }

  const handleDelete = async (m: DecisionModel) => {
    const ok = await confirmDialog({
      title: `确认删除受管模型「${m.title}」？`,
      body: '删除后该模型将无法用于发起新评估，但既有历史决策记录仍完整保留。',
      confirmLabel: '确认删除',
      danger: true,
    })
    if (!ok) return
    try {
      await api.decisions.deleteModel(m.model_id)
      toast.ok('已删除模型')
      await loadModels()
    } catch (err) {
      toast.error(err)
    }
  }

  return (
    <div className="flex h-full flex-col" data-model-library="">
      <PageHeader
        icon={<Layers size={14} />}
        title="受管决策模型库"
        subtitle="统一管理内置标准模板、自定义公式模型与工作表升级模型，发布前强制黄金样例校验"
        actions={
          <div className="flex items-center gap-2">
            <Link to="/decisions" className="btn btn-xs btn-ghost">
              <ArrowLeft size={12} aria-hidden /> 返回决策主页
            </Link>
            <button
              type="button"
              className="btn btn-xs btn-primary"
              onClick={() => openEditor(makeBlankModel(), 'create')}
              data-model-create=""
            >
              <Plus size={12} aria-hidden /> 新建模型
            </button>
          </div>
        }
      />

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-5xl space-y-4 p-4">
          {/* 顶层标签切换：模型清单 / 运行表现与校准 */}
          <div className="flex flex-wrap items-center gap-1.5 border-b pb-2.5">
            <button
              type="button"
              className={`btn btn-xs ${activeTab === 'models' ? 'btn-primary' : 'btn-ghost'}`}
              onClick={() => setActiveTab('models')}
              data-model-tab="models"
            >
              模型清单（{models.length}）
            </button>
            <button
              type="button"
              className={`btn btn-xs ${activeTab === 'performance' ? 'btn-primary' : 'btn-ghost'}`}
              onClick={() => setActiveTab('performance')}
              data-model-tab="performance"
            >
              运行表现与校准
            </button>
          </div>

          {activeTab === 'performance' ? (
            <ModelPerformanceTab
              models={models}
              onDraftCreated={async (draft) => {
                await loadModels()
                setActiveTab('models')
                openEditor(draft, 'edit')
              }}
            />
          ) : (
            <>
          {/* 筛选栏 */}
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5">
              {(
                [
                  ['all', '全部'],
                  ['published', '已发布'],
                  ['draft', '草稿'],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className={`btn btn-xs ${statusFilter === key ? 'btn-primary' : 'btn-ghost'}`}
                  onClick={() => setStatusFilter(key)}
                >
                  {label}
                </button>
              ))}
            </div>
            <input
              type="search"
              className="field w-64 text-xs"
              placeholder="搜索模型名称、标识或行业…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>

          {/* 黄金样例校验回执 */}
          {goldenReport && (
            <div
              className="rounded-lg border p-3 text-xs space-y-1.5"
              style={{
                borderColor: 'color-mix(in srgb, var(--st-done) 45%, var(--border))',
                background: 'var(--st-done-soft)',
              }}
              data-golden-verification=""
            >
              <div className="flex items-center justify-between">
                <span className="inline-flex items-center gap-1.5 font-semibold" style={{ color: 'var(--st-done)' }}>
                  <CheckCircle2 size={13} aria-hidden /> 模型 `{goldenReport.modelId}` 黄金样例校验通过（{goldenReport.items.length} 条）
                </span>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setGoldenReport(null)}>
                  <X size={11} />
                </button>
              </div>
            </div>
          )}

          {/* 模型编辑器抽屉 */}
          {editing && (
            <section className="rounded-lg border border-[var(--accent)] bg-panel p-4 space-y-3" data-model-editor="">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b pb-2">
                <div className="text-xs font-semibold text-fg">
                  {editing.mode === 'create' ? '新建受管决策模型' : `编辑受管模型 · ${editing.modelId}`}
                </div>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    className={`btn btn-xs ${!jsonMode ? 'btn-primary' : 'btn-ghost'}`}
                    onClick={() => setJsonMode(false)}
                  >
                    表单模式
                  </button>
                  <button
                    type="button"
                    className={`btn btn-xs ${jsonMode ? 'btn-primary' : 'btn-ghost'}`}
                    onClick={() => {
                      try {
                        const base = JSON.parse(jsonText)
                        setJsonText(
                          JSON.stringify(
                            {
                              ...base,
                              model_id: modelIdInput.trim(),
                              title: title.trim(),
                              industry: industry.trim(),
                              approver_role: approverRole.trim(),
                              approver_groups: approverGroupsText
                                .split(/[,，、\n]/)
                                .map((s) => s.trim())
                                .filter(Boolean),
                              approval_policy: approvalPolicy,
                              max_autonomy: maxAutonomy,
                              execution_environment: executionEnv,
                              default_review_days: Math.max(1, Math.min(365, Math.round(Number(defaultReviewDays) || 30))),
                              l3_guardrails: l3GuardrailsText
                                .split('\n')
                                .map((s) => s.trim())
                                .filter(Boolean),
                              description: description.trim(),
                              facts: editingFacts,
                              hard_constraints: constraintsText
                                .split('\n')
                                .map((s) => s.trim())
                                .filter(Boolean),
                            },
                            null,
                            2,
                          ),
                        )
                      } catch {
                        /* 保留原 JSON */
                      }
                      setJsonMode(true)
                    }}
                  >
                    高级 JSON
                  </button>
                  <button type="button" className="btn btn-xs btn-ghost" onClick={() => setEditing(null)}>
                    <X size={12} />
                  </button>
                </div>
              </div>

              <form className="space-y-3" onSubmit={(e) => void handleSaveEditor(e)}>
                {!jsonMode ? (
                  <div className="space-y-3">
                    <div className="grid gap-3 sm:grid-cols-2">
                      <label className="space-y-1 text-2xs">
                        <span className="font-medium text-dim">模型标识（小写字母与连字符）</span>
                        <input
                          type="text"
                          className="field mono w-full text-xs"
                          value={modelIdInput}
                          onChange={(e) => setModelIdInput(e.target.value)}
                          disabled={editing.mode === 'edit'}
                          required
                        />
                      </label>
                      <label className="space-y-1 text-2xs">
                        <span className="font-medium text-dim">模型名称</span>
                        <input
                          type="text"
                          className="field w-full text-xs"
                          value={title}
                          onChange={(e) => setTitle(e.target.value)}
                          required
                        />
                      </label>
                      <label className="space-y-1 text-2xs">
                        <span className="font-medium text-dim">适用领域</span>
                        <input
                          type="text"
                          className="field w-full text-xs"
                          value={industry}
                          onChange={(e) => setIndustry(e.target.value)}
                        />
                      </label>
                      <label className="space-y-1 text-2xs">
                        <span className="font-medium text-dim">审批角色</span>
                        <input
                          type="text"
                          className="field w-full text-xs"
                          value={approverRole}
                          onChange={(e) => setApproverRole(e.target.value)}
                        />
                      </label>
                      <label className="space-y-1 text-2xs">
                        <span className="font-medium text-dim">审批用户组（多个以逗号分隔，留空默认管理员组）</span>
                        <input
                          type="text"
                          className="field w-full text-xs"
                          placeholder="如：finance-approvers, ops-leads"
                          value={approverGroupsText}
                          onChange={(e) => setApproverGroupsText(e.target.value)}
                          data-model-approver-groups=""
                        />
                      </label>
                      <div className="grid grid-cols-2 gap-2">
                        <label className="space-y-1 text-2xs">
                          <span className="font-medium text-dim">最高自动化等级</span>
                          <select
                            className="field w-full text-xs"
                            value={maxAutonomy}
                            onChange={(e) => setMaxAutonomy(e.target.value as 'L1' | 'L2' | 'L3')}
                            data-model-max-autonomy=""
                          >
                            <option value="L1">仅供参考</option>
                            <option value="L2">需要审批</option>
                            <option value="L3">护栏内自动执行</option>
                          </select>
                        </label>
                        <label className="space-y-1 text-2xs">
                          <span className="font-medium text-dim">审批策略</span>
                          <select
                            className="field w-full text-xs"
                            value={approvalPolicy}
                            onChange={(e) => setApprovalPolicy(e.target.value as 'any' | 'all')}
                            data-model-approval-policy=""
                          >
                            <option value="any">任一人审批</option>
                            <option value="all">全部会签</option>
                          </select>
                        </label>
                      </div>
                      <label className="space-y-1 text-2xs">
                        <span className="font-medium text-dim">执行写回环境（外部调用须同时开启服务端开关）</span>
                        <select
                          className="field w-full text-xs"
                          value={executionEnv}
                          onChange={(e) => setExecutionEnv(e.target.value as 'ledger_only' | 'simulated' | 'live')}
                          data-model-execution-env=""
                        >
                          <option value="ledger_only">仅落账（默认，只记录回执不调用外部系统）</option>
                          <option value="simulated">模拟演练（生成演练回执）</option>
                          <option value="live">真实外部调用（须服务端开启写回总开关）</option>
                        </select>
                      </label>
                      <label className="space-y-1 text-2xs">
                        <span className="font-medium text-dim">默认自动复盘周期（天，1–365）</span>
                        <input
                          type="number"
                          min={1}
                          max={365}
                          step={1}
                          className="field tnum w-full text-xs"
                          value={defaultReviewDays}
                          onChange={(e) => setDefaultReviewDays(e.target.value)}
                          data-model-review-days=""
                        />
                      </label>
                    </div>
                    <label className="block space-y-1 text-2xs">
                      <span className="font-medium text-dim">模型说明</span>
                      <input
                        type="text"
                        className="field w-full text-xs"
                        value={description}
                        onChange={(e) => setDescription(e.target.value)}
                      />
                    </label>
                    <ModelFactsBindingEditor
                      facts={editingFacts}
                      metrics={catalogMetrics}
                      onChange={setEditingFacts}
                    />
                    <label className="block space-y-1 text-2xs">
                      <span className="font-medium text-dim">硬约束表达式（每行一条）</span>
                      <textarea
                        rows={2}
                        className="field mono w-full text-xs"
                        value={constraintsText}
                        onChange={(e) => setConstraintsText(e.target.value)}
                      />
                    </label>
                    <label className="block space-y-1 text-2xs">
                      <span className="font-medium text-dim">L3 护栏表达式（每行一条；最高等级为 L3 时必须非空且全过才免批）</span>
                      <textarea
                        rows={2}
                        className="field mono w-full text-xs"
                        placeholder="如：net_value_cny >= 0"
                        value={l3GuardrailsText}
                        onChange={(e) => setL3GuardrailsText(e.target.value)}
                        data-model-l3-guardrails=""
                      />
                    </label>
                    <div className="text-2xs text-faint">
                      提示：如需调整公式、选项杠杆、随机扰动分布或黄金回归样例，请切换至右上角「高级 JSON」编辑。
                    </div>
                  </div>
                ) : (
                  <textarea
                    rows={16}
                    className="field mono w-full text-2xs"
                    value={jsonText}
                    onChange={(e) => setJsonText(e.target.value)}
                  />
                )}

                <div className="flex justify-end gap-2">
                  <button type="button" className="btn btn-xs btn-ghost" onClick={() => setEditing(null)}>
                    取消
                  </button>
                  <button type="submit" className="btn btn-xs btn-primary" disabled={saving} data-model-save="">
                    {saving ? <Spinner size={11} /> : <Save size={11} aria-hidden />} 保存模型
                  </button>
                </div>
              </form>
            </section>
          )}

          {/* 模型列表 */}
          {loading ? (
            <div className="flex items-center gap-2 py-8 text-xs text-faint">
              <Spinner size={13} /> 正在载入模型库…
            </div>
          ) : filtered.length === 0 ? (
            <EmptyState icon={<Layers size={24} />} title="没有匹配的受管决策模型" />
          ) : (
            <div className="space-y-2.5">
              {filtered.map((m) => {
                const isBuiltin = m.source === 'builtin'
                const isDraft = m.status === 'draft'
                return (
                  <div
                    key={`${m.model_id}@${m.version}`}
                    className="flex flex-col justify-between gap-3 rounded-lg border bg-panel p-3.5 sm:flex-row sm:items-center"
                    data-model-card={m.model_id}
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-xs font-semibold text-fg">{m.title}</span>
                        <span className="mono chip">{m.model_id}@{m.version}</span>
                        <span
                          className="rounded px-1.5 py-0.5 text-2xs font-medium"
                          style={{
                            color: isDraft ? 'var(--st-waiting)' : 'var(--st-done)',
                            background: isDraft ? 'var(--st-waiting-soft)' : 'var(--st-done-soft)',
                          }}
                        >
                          {isDraft ? '草稿' : '已发布'}
                        </span>
                        <span className="chip">{m.industry}</span>
                        <span className="chip">{isBuiltin ? '内置标准' : m.source === 'promoted' ? '工作表升级' : '自定义'}</span>
                      </div>
                      <p className="text-2xs leading-relaxed text-dim">{m.description}</p>
                      <div className="flex flex-wrap items-center gap-2 text-2xs text-faint">
                        <span>{m.compute === 'solver' ? 'Python 求解器' : 'AST 公式引擎'}</span>
                        <span>·</span>
                        <span>{m.facts?.length ?? 0} 项输入事实</span>
                        <span>·</span>
                        <span>{m.golden_cases?.length ?? 0} 条黄金样例</span>
                        <span>·</span>
                        <span>审批：{m.approver_role}</span>
                        <span>·</span>
                        <span>上限 {m.max_autonomy ?? m.default_autonomy ?? 'L2'}</span>
                        <span>·</span>
                        {m.approver_groups && m.approver_groups.length > 0 ? (
                          <span>
                            审批组：{m.approver_groups.join('、')}（{m.approval_policy === 'all' ? '会签' : '任一人'}）
                          </span>
                        ) : (
                          <span style={{ color: 'var(--st-waiting)' }}>未配置审批组（默认管理员组）</span>
                        )}
                      </div>
                    </div>

                    <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                      {!isDraft && (
                        <button
                          type="button"
                          className="btn btn-xs btn-primary"
                          onClick={() => navigate(`/decisions?model=${encodeURIComponent(m.model_id)}`)}
                        >
                          <Play size={11} aria-hidden /> 评估
                        </button>
                      )}
                      {isBuiltin ? (
                        <button
                          type="button"
                          className="btn btn-xs"
                          onClick={() =>
                            openEditor(
                              {
                                ...m,
                                model_id: `${m.model_id}-custom`,
                                title: `${m.title}（自定义副本）`,
                                status: 'draft',
                                source: 'custom',
                              },
                              'create',
                            )
                          }
                        >
                          <Copy size={11} aria-hidden /> 另存为本企业模型并绑定口径
                        </button>
                      ) : (
                        <>
                          <button type="button" className="btn btn-xs" onClick={() => openEditor(m, 'edit')}>
                            <Pencil size={11} aria-hidden /> 编辑
                          </button>
                          <button
                            type="button"
                            className="btn btn-xs"
                            disabled={publishingId === m.model_id}
                            onClick={() => void handlePublish(m)}
                            data-model-publish={m.model_id}
                          >
                            {publishingId === m.model_id ? <Spinner size={11} /> : <Rocket size={11} aria-hidden />}
                            {isDraft ? '校验并发布' : '发布新版'}
                          </button>
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost text-[var(--st-failed)]"
                            onClick={() => void handleDelete(m)}
                          >
                            <Trash2 size={11} aria-hidden />
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
