/**
 * 企业决策智能前端 API 客户端（/api/decisions* 与 /api/decision-models*）。
 *
 * 类型唯一来源为 `@agentlab/sdk`，前端直接复用并透传导出，避免两份接口契约漂移。
 */
import type {
  ApprovalStatus,
  AutonomyLevel,
  BreakEven,
  CalibrationProposal,
  CausalGrade,
  ContextEntityItem,
  ContextMetricItem,
  ContextTableItem,
  DataBasisKind,
  DecisionAssumption,
  DecisionContextResponse,
  DecisionEconomicAudit,
  DecisionEvidenceRef,
  DecisionExecutionReceipt,
  DecisionExecutionResult,
  DecisionMissingInput,
  DecisionModel,
  DecisionModelSummary,
  DecisionOption,
  DecisionOutput,
  DecisionPreflightCheck,
  DecisionRecord,
  DecisionSimulationSummary,
  DecisionStageTrace,
  DecisionStatus,
  DecisionSubmitApprovalResult,
  DecisionSummaryDriftedItem,
  DecisionSummaryModelOverride,
  DecisionSummaryPendingItem,
  DecisionSummaryReport,
  DecisionSummaryRiskAssumption,
  DecisionTableSample,
  DecisionTurnContext,
  DecisiveAssumption,
  DriftReport,
  ExploreResult,
  FactDef,
  FactRoleKind,
  FactSourceKind,
  IntakeIntent,
  IntakeResult,
  L3GuardrailResult,
  ModelPerformanceReport,
  OptConstraint,
  OptObjective,
  OptTerm,
  OptVariable,
  OptimizationDraft,
  OptimizationPayload,
  OptimizationSolution,
  OptionDef,
  OptionFeasibility,
  OverrideReasonCode,
  PilotDesignResult,
  PlausibilityFinding,
  PolicyDef,
  PolicyReplayReport,
  ProblemShape,
  PromotionBindingSuggestion,
  PromotionConstraintSuggestion,
  PromotionUnmatchedParam,
  RankingMode,
  ShadowPriceItem,
  SimulationDistribution,
  SimulationSpec,
  TableColumnDef,
  TornadoBar,
  TurnMappedDetail,
  TurnPrefillResult,
  TurnRejectedMapping,
  UiMetricSpec,
  Worksheet,
  WorksheetBuildFailure,
  WorksheetObjective,
  WorksheetParameter,
  WorksheetPayload,
  WorksheetPromotionSuggestion,
  WorksheetSimulationResult,
} from '@agentlab/sdk'
import { del, get, post, put } from './http'
import type { PlatformJob } from './jobs'

export type {
  ApprovalStatus,
  AutonomyLevel,
  BreakEven,
  CalibrationProposal,
  CausalGrade,
  ContextEntityItem,
  ContextMetricItem,
  ContextTableItem,
  DataBasisKind,
  DecisionAssumption,
  DecisionContextResponse,
  DecisionEconomicAudit,
  DecisionEvidenceRef,
  DecisionExecutionReceipt,
  DecisionExecutionResult,
  DecisionMissingInput,
  DecisionModel,
  DecisionModelSummary,
  DecisionOption,
  DecisionOutput,
  DecisionPreflightCheck,
  DecisionRecord,
  DecisionSimulationSummary,
  DecisionStageTrace,
  DecisionStatus,
  DecisionSubmitApprovalResult,
  DecisionSummaryDriftedItem,
  DecisionSummaryModelOverride,
  DecisionSummaryPendingItem,
  DecisionSummaryReport,
  DecisionSummaryRiskAssumption,
  DecisionTableSample,
  DecisionTurnContext,
  DecisiveAssumption,
  DriftReport,
  ExploreResult,
  FactDef,
  FactRoleKind,
  FactSourceKind,
  IntakeIntent,
  IntakeResult,
  L3GuardrailResult,
  ModelPerformanceReport,
  OptConstraint,
  OptObjective,
  OptTerm,
  OptVariable,
  OptimizationDraft,
  OptimizationPayload,
  OptimizationSolution,
  OptionDef,
  OptionFeasibility,
  OverrideReasonCode,
  PilotDesignResult,
  PlausibilityFinding,
  PolicyDef,
  PolicyReplayReport,
  ProblemShape,
  PromotionBindingSuggestion,
  PromotionConstraintSuggestion,
  PromotionUnmatchedParam,
  RankingMode,
  ShadowPriceItem,
  SimulationDistribution,
  SimulationSpec,
  TableColumnDef,
  TornadoBar,
  TurnMappedDetail,
  TurnPrefillResult,
  TurnRejectedMapping,
  UiMetricSpec,
  Worksheet,
  WorksheetBuildFailure,
  WorksheetObjective,
  WorksheetParameter,
  WorksheetPayload,
  WorksheetPromotionSuggestion,
  WorksheetSimulationResult,
}

export const decisions = {
  intake: (body: { problem?: string; turn_id?: string | null; use_llm?: boolean }) =>
    post<IntakeResult>('/decisions/intake', body),

  context: (turnId?: string | null) =>
    get<DecisionContextResponse>(
      turnId ? `/decisions/context?turn_id=${encodeURIComponent(turnId)}` : '/decisions/context',
    ),

  summary: () => get<DecisionSummaryReport>('/decisions/summary'),

  prefillTurn: (body: { model_id: string; turn_id: string; use_llm?: boolean }) =>
    post<TurnPrefillResult>('/decisions/prefill-turn', body),

  tableSample: (body: { datasource: string; table: string; limit?: number }) =>
    post<DecisionTableSample>('/decisions/table-sample', body),

  harvestOutcomes: (body: { now?: string; limit?: number } = {}) =>
    post<{
      checked: number
      due_count: number
      harvested_count: number
      skipped_count: number
      harvested: Array<Record<string, unknown>>
      due_without_bindings: string[]
      errors: Array<{ decision_id: string; error: string }>
      run_at: string
    }>('/decisions/harvest-outcomes', body),

  optimize: (body: { problem?: string; turn_id?: string | null; use_llm?: boolean; draft?: OptimizationDraft }) =>
    post<OptimizationPayload>('/decisions/optimize', body),

  solveOptimization: (draft: OptimizationDraft) => post<OptimizationPayload>('/decisions/optimize/solve', draft),

  promoteOptimization: (body: { draft: OptimizationDraft; model_id?: string }) =>
    post<{ model: DecisionModel; solution: OptimizationSolution }>('/decisions/optimize/promote', body),

  createWorksheet: (body: {
    problem?: string
    turn_id?: string | null
    use_llm?: boolean
    degraded_from_combinatorial?: boolean
  }) => post<WorksheetPayload>('/decisions/worksheets', body),

  createWorksheetBackground: (body: {
    problem?: string
    turn_id?: string | null
    use_llm?: boolean
    degraded_from_combinatorial?: boolean
  }) => post<PlatformJob>('/decisions/worksheets?background=true', body),

  rebuildWorksheet: (worksheetId: string, body: { use_llm?: boolean } = { use_llm: true }) =>
    post<WorksheetPayload>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/rebuild`, body),

  rebuildWorksheetBackground: (worksheetId: string, body: { use_llm?: boolean } = { use_llm: true }) =>
    post<PlatformJob>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/rebuild?background=true`, body),

  listWorksheets: (limit = 30) =>
    get<{ worksheets: Worksheet[]; count: number }>(`/decisions/worksheets?limit=${limit}`),

  getWorksheet: (worksheetId: string) =>
    get<WorksheetPayload>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}`),

  updateWorksheet: (
    worksheetId: string,
    body: {
      problem?: string
      parameters?: WorksheetParameter[]
      options?: OptionDef[]
      formulas?: Record<string, string>
      objectives?: WorksheetObjective[]
      hard_constraints?: string[]
      ranking_mode?: RankingMode
      outcome_key?: string
      ui_metrics?: UiMetricSpec[]
    },
  ) => put<WorksheetPayload>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}`, body),

  evaluateWorksheet: (
    worksheetId: string,
    overrides: Record<string, number>,
    opts?: {
      ranking_mode?: RankingMode
      objective_weights?: Record<string, number>
      objective_directions?: Record<string, 'maximize' | 'minimize'>
    },
  ) =>
    post<ExploreResult>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/evaluate`, {
      overrides,
      ...(opts ?? {}),
    }),

  simulateWorksheet: (
    worksheetId: string,
    body: {
      trials?: number
      seed?: number
      distributions?: Record<string, Record<string, unknown>>
      overrides?: Record<string, number>
      ranking_mode?: RankingMode
      objective_weights?: Record<string, number>
      objective_directions?: Record<string, 'maximize' | 'minimize'>
    } = {},
  ) => post<WorksheetSimulationResult>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/simulate`, body),

  simulateWorksheetBackground: (
    worksheetId: string,
    body: {
      trials?: number
      seed?: number
      distributions?: Record<string, Record<string, unknown>>
      overrides?: Record<string, number>
      ranking_mode?: RankingMode
      objective_weights?: Record<string, number>
      objective_directions?: Record<string, 'maximize' | 'minimize'>
    } = {},
  ) => post<PlatformJob>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/simulate?background=true`, body),

  suggestWorksheetPromotion: (
    worksheetId: string,
    body: { use_llm?: boolean } = { use_llm: true },
  ) =>
    post<WorksheetPromotionSuggestion>(
      `/decisions/worksheets/${encodeURIComponent(worksheetId)}/suggest-promotion`,
      body,
    ),

  promoteWorksheet: (
    worksheetId: string,
    body: {
      model_id?: string
      title?: string
      industry?: string
      approver_role?: string
      fact_bindings?: Record<string, string>
      hard_constraints?: string[]
    },
  ) =>
    post<{ model: DecisionModel; worksheet: Worksheet }>(
      `/decisions/worksheets/${encodeURIComponent(worksheetId)}/promote`,
      body,
    ),

  pilotDesign: (
    worksheetId: string,
    body: {
      param_key: string
      param_label?: string
      metric_kind: 'proportion' | 'mean'
      baseline_value: number
      mde: number
      std_dev?: number
      daily_traffic?: number
      alpha?: number
      power?: number
      treatment_share?: number
    },
  ) => post<PilotDesignResult>(`/decisions/worksheets/${encodeURIComponent(worksheetId)}/pilot-design`, body),

  pilotComplete: (
    worksheetId: string,
    body: {
      param_key: string
      observed_value: number
      sample_size: number
      p_value?: number
      passed?: boolean
      notes?: string
    },
  ) =>
    post<WorksheetPayload & { upgraded_param: WorksheetParameter }>(
      `/decisions/worksheets/${encodeURIComponent(worksheetId)}/pilot-complete`,
      body,
    ),

  listModels: (opts?: { status?: string; industry?: string }) => {
    const qs = new URLSearchParams()
    if (opts?.status) qs.set('status', opts.status)
    if (opts?.industry) qs.set('industry', opts.industry)
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ models: DecisionModel[]; count: number }>(`/decision-models${suffix}`)
  },

  getModel: (modelId: string, version?: string) =>
    get<{ model: DecisionModel }>(
      version
        ? `/decision-models/${encodeURIComponent(modelId)}?version=${encodeURIComponent(version)}`
        : `/decision-models/${encodeURIComponent(modelId)}`,
    ),

  createModel: (model: Partial<DecisionModel>) => post<{ model: DecisionModel }>('/decision-models', model),

  updateModel: (modelId: string, model: Partial<DecisionModel>) =>
    put<{ model: DecisionModel }>(`/decision-models/${encodeURIComponent(modelId)}`, model),

  publishModel: (modelId: string) =>
    put<{ model: DecisionModel; golden_verification: Array<Record<string, unknown>> }>(
      `/decision-models/${encodeURIComponent(modelId)}/publish`,
      {},
    ),

  deleteModel: (modelId: string) => del(`/decision-models/${encodeURIComponent(modelId)}`),

  getModelPerformance: (modelId: string, limit = 200) =>
    get<ModelPerformanceReport>(`/decision-models/${encodeURIComponent(modelId)}/performance?limit=${limit}`),

  replayModel: (
    modelId: string,
    body: {
      policy_overrides?: Record<string, unknown>
      assumptions_override?: Record<string, unknown>
      hard_constraints_override?: string[]
      limit?: number
    } = {},
  ) => post<PolicyReplayReport>(`/decision-models/${encodeURIComponent(modelId)}/replay`, body),

  replayModelBackground: (
    modelId: string,
    body: {
      policy_overrides?: Record<string, unknown>
      assumptions_override?: Record<string, unknown>
      hard_constraints_override?: string[]
      limit?: number
    } = {},
  ) => post<PlatformJob>(`/decision-models/${encodeURIComponent(modelId)}/replay?background=true`, body),

  acceptCalibration: (
    modelId: string,
    body: {
      proposal_id?: string
      policy_overrides?: Record<string, unknown>
      assumptions_override?: Record<string, unknown>
      note?: string
    },
  ) =>
    post<{ model: DecisionModel; summary: string }>(
      `/decision-models/${encodeURIComponent(modelId)}/calibration/accept`,
      body,
    ),

  evaluate: (body: Record<string, unknown>) => post<DecisionOutput>('/decisions', body),

  evaluateBackground: (body: Record<string, unknown>) => post<PlatformJob>('/decisions?background=true', body),

  list: (opts?: { status?: string; model_id?: string; decision_domain?: string; limit?: number }) => {
    const qs = new URLSearchParams()
    if (opts?.status) qs.set('status', opts.status)
    if (opts?.model_id) qs.set('model_id', opts.model_id)
    if (opts?.decision_domain) qs.set('decision_domain', opts.decision_domain)
    if (opts?.limit) qs.set('limit', String(opts.limit))
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return get<{ decisions: DecisionRecord[]; count: number }>(`/decisions${suffix}`)
  },

  get: (decisionId: string) => get<DecisionRecord>(`/decisions/${encodeURIComponent(decisionId)}`),

  submitApproval: (
    decisionId: string,
    body: {
      option_id?: string
      override_reason_code?: OverrideReasonCode
      override_reason_note?: string
    },
  ) => post<DecisionSubmitApprovalResult>(`/decisions/${encodeURIComponent(decisionId)}/submit-approval`, body),

  execute: (
    decisionId: string,
    body: {
      option_id?: string
      approved?: boolean
      environment?: 'ledger_only' | 'simulated' | 'live' | 'test' | 'prod'
      override_reason_code?: OverrideReasonCode
      override_note?: string
      idempotency_key?: string
    } = {},
  ) => post<DecisionExecutionResult>(`/decisions/${encodeURIComponent(decisionId)}/execute`, body),

  executeBackground: (
    decisionId: string,
    body: {
      option_id?: string
      approved?: boolean
      environment?: 'ledger_only' | 'simulated' | 'live' | 'test' | 'prod'
    } = {},
  ) => post<PlatformJob>(`/decisions/${encodeURIComponent(decisionId)}/execute?background=true`, body),

  rollback: (
    decisionId: string,
    body: { reason?: string; environment?: 'ledger_only' | 'simulated' | 'live' | 'test' | 'prod' } = {},
  ) => post<Record<string, unknown>>(`/decisions/${encodeURIComponent(decisionId)}/rollback`, body),

  recordOutcome: (
    decisionId: string,
    body: {
      actual_metrics: Record<string, number>
      notes?: string
      drift_threshold?: number
    },
  ) =>
    post<{ decision: DecisionRecord; drift_report: DriftReport }>(
      `/decisions/${encodeURIComponent(decisionId)}/outcome`,
      body,
    ),

  experimental: {
    listReservations: () =>
      get<{ reservations: Array<Record<string, unknown>>; count: number }>('/decisions/experimental/reservations'),
    listTriggers: () =>
      get<{ triggers: Array<Record<string, unknown>>; count: number }>('/decisions/experimental/triggers'),
    getCalibration: (methodId?: string) =>
      get<Record<string, unknown>>(
        methodId
          ? `/decisions/experimental/calibration?method_id=${encodeURIComponent(methodId)}`
          : '/decisions/experimental/calibration',
      ),
  },
}
