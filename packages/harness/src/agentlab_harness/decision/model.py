"""统一企业决策模型与假设推演工作表数据结构（纯内核，零 `app.*` 依赖）。

本模块取代原先分散在 `methods.py`、`universal.py`、`composer.py` 模板、`blueprints.py`
与前端预设里的 5 套重复定义，统一收敛为两套清晰契约：
- 路径 A（探索式假设推演）：`Parameter` / `Worksheet` / `TornadoBar` / `BreakEven` / `ExploreResult`
- 路径 B（受管企业决策）：`FactDef` / `OptionDef` / `SimulationSpec` / `DecisionModel` / `DecisionRecord`
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from agentlab_harness.decision.schema import AutonomyLevel, CausalGrade, DecisionStatus, ObjectiveSpec, utc_iso
from agentlab_harness.decision.semantics import DimensionKind, infer_dimension

RankingMode = Literal["weighted", "lexicographic"]
ProblemShape = Literal["compare_options", "combinatorial", "diagnostic", "forecast", "realtime_control"]
ApprovalPolicyKind = Literal["any", "all"]
ExecutionEnvironmentKind = Literal["ledger_only", "simulated", "live"]
DistributionSourceKind = Literal["history", "forecast", "ai_assumption", "user_defined"]
FactRoleKind = Literal["historical_fact", "effect_assumption", "business_param"]

_AUTONOMY_ORDER: dict[str, int] = {"L1": 1, "L2": 2, "L3": 3, "L4": 4}


class TableColumnDef(BaseModel):
    """表格型输入项的单列元数据定义（供工单清单、排班表等批量输入使用）。"""

    key: str
    label: str
    value_type: Literal["string", "number", "integer", "boolean", "string_list"] = "string"
    unit: str = ""
    required: bool = False
    default: Any = None


class FactDef(BaseModel):
    """受管决策模型的业务事实输入项定义。"""

    key: str
    label: str
    unit: str = ""
    dimension: DimensionKind = "unknown"
    role: FactRoleKind = "historical_fact"
    binding: str | None = None  # metric://... | sql://... | caliber://... ; None 表示待人工填写
    default: float | str | list[dict[str, Any]] | None = None
    required: bool = True
    is_percent: bool = False
    value_type: Literal["number", "integer", "percent", "string", "table"] = "number"
    columns: list[TableColumnDef] = Field(default_factory=list)
    min: float | None = None
    max: float | None = None
    step: float | None = None
    hint: str = ""
    evidence_grade: CausalGrade = "explicit_assumption"
    evidence_source: str | None = None

    def resolved_dimension(self) -> DimensionKind:
        if self.dimension != "unknown":
            return self.dimension
        return infer_dimension(unit=self.unit, key=self.key, label=self.label)


class PolicyDef(BaseModel):
    """受管决策模型的可治理护栏/政策红线参数定义。"""

    key: str
    label: str
    unit: str = ""
    default: float = 0.0
    is_percent: bool = False
    min: float | None = None
    max: float | None = None
    step: float | None = None
    hint: str = ""
    evidence_grade: CausalGrade = "explicit_assumption"
    evidence_source: str | None = None


class OptionDef(BaseModel):
    """候选行动方案定义（含杠杆参数、杠杆元信息与优势/代价权衡说明）。"""

    option_id: str
    summary: str
    is_baseline: bool = False
    levers: dict[str, float] = Field(default_factory=dict)
    lever_meta: dict[str, dict[str, str]] = Field(default_factory=dict)
    formulas: dict[str, str] = Field(default_factory=dict)
    trade_offs: list[str] = Field(default_factory=list)
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)


class SimulationDistribution(BaseModel):
    """受管模型显式声明的不确定性随机扰动分布。"""

    variable: str
    label: str
    kind: Literal["normal", "uniform", "triangular", "lognormal"] = "normal"
    mean: float = 0.0
    std: float = 0.05
    low: float | None = None
    high: float | None = None
    mode: float | None = None
    apply_mode: Literal["relative", "absolute"] = "absolute"


class SimulationSpec(BaseModel):
    """受管模型声明的蒙特卡洛模拟配置（默认 2,000 次；同步上限 20,000 次，后台作业上限 200,000 次）。"""

    trials: int = Field(default=2000, ge=100, le=200000)
    seed: int = 42
    distributions: list[SimulationDistribution] = Field(default_factory=list)


class UiMetricSpec(BaseModel):
    """决策对比表与指标卡渲染契约。"""

    key: str
    label: str
    unit: str = ""
    format: Literal["number", "currency_cny", "percent", "days"] = "number"
    direction: Literal["maximize", "minimize"] = "maximize"


class DecisionModel(BaseModel):
    """企业受管决策模型统一定义（取代方法、蓝图、模板与前端预设 5 处重复定义）。"""

    model_id: str
    version: str = "1.0.0"
    title: str
    description: str = ""
    industry: str = "全行业通用"
    decision_domain: str = "general.scenario_decision"
    status: Literal["draft", "published", "archived"] = "published"
    compute: Literal["formula", "solver"] = "formula"
    solver_key: str | None = None  # compute="solver" 时指向 solvers.registry 中的注册求解器
    execution_engine: str = "deterministic_ast_formula"
    facts: list[FactDef] = Field(default_factory=list)
    options: list[OptionDef] = Field(default_factory=list)
    formulas: dict[str, str] = Field(default_factory=dict)
    ui_metrics: list[UiMetricSpec] = Field(default_factory=list)
    objectives: list[ObjectiveSpec] = Field(default_factory=list)
    ranking_mode: RankingMode = "weighted"
    hard_constraints: list[str] = Field(default_factory=list)
    policy: dict[str, float] = Field(default_factory=dict)
    policy_defs: list[PolicyDef] = Field(default_factory=list)
    default_assumptions: dict[str, float] = Field(default_factory=dict)
    l3_guardrails: list[str] = Field(default_factory=list)
    simulation: SimulationSpec | None = None
    approver_role: str = "业务负责人审批"
    approver_groups: list[str] = Field(default_factory=list)
    approval_policy: ApprovalPolicyKind = "any"
    default_autonomy: AutonomyLevel = "L2"
    max_autonomy: AutonomyLevel | None = None
    execution_environment: ExecutionEnvironmentKind = "ledger_only"
    freshness_ttl_seconds: int = 1800
    ttl_seconds: int = 14400
    default_review_days: int = Field(default=30, ge=1, le=365)
    outcome_metric_bindings: dict[str, str] = Field(default_factory=dict)
    golden_cases: list[dict[str, Any]] = Field(default_factory=list)
    source: Literal["builtin", "custom", "promoted"] = "custom"
    bound_metrics: list[str] = Field(default_factory=list)
    bound_entities: list[str] = Field(default_factory=list)
    promoted_from_worksheet_id: str | None = None
    created_by: str | None = None
    created_at: str = Field(default_factory=utc_iso)
    updated_at: str = Field(default_factory=utc_iso)

    @model_validator(mode="after")
    def _ensure_governance_defaults(self) -> "DecisionModel":
        if self.max_autonomy is None:
            self.max_autonomy = self.default_autonomy
        elif _AUTONOMY_ORDER.get(self.max_autonomy, 2) < _AUTONOMY_ORDER.get(self.default_autonomy, 2):
            self.max_autonomy = self.default_autonomy
        self.approver_groups = list(dict.fromkeys(str(g).strip() for g in self.approver_groups if str(g).strip()))
        self.l3_guardrails = [str(g).strip() for g in self.l3_guardrails if str(g).strip()]
        return self

    @property
    def versioned_id(self) -> str:
        return f"{self.model_id}@{self.version}"

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "version": self.version,
            "versioned_id": self.versioned_id,
            "title": self.title,
            "description": self.description,
            "industry": self.industry,
            "decision_domain": self.decision_domain,
            "status": self.status,
            "compute": self.compute,
            "solver_key": self.solver_key,
            "approver_role": self.approver_role,
            "approver_groups": list(self.approver_groups),
            "approval_policy": self.approval_policy,
            "default_autonomy": self.default_autonomy,
            "max_autonomy": self.max_autonomy or self.default_autonomy,
            "execution_environment": self.execution_environment,
            "default_review_days": self.default_review_days,
            "outcome_metric_bindings": dict(self.outcome_metric_bindings),
            "l3_guardrails": list(self.l3_guardrails),
            "has_simulation": self.simulation is not None and bool(self.simulation.distributions),
            "simulation_trials": self.simulation.trials if self.simulation else 0,
            "golden_cases_count": len(self.golden_cases),
            "source": self.source,
            "updated_at": self.updated_at,
        }


class DecisionRecord(BaseModel):
    """受管决策评估持久化记录。"""

    decision_id: str
    request_id: str = ""
    model_id: str = ""
    model_version: str = "1.0.0"
    decision_domain: str = ""
    trigger_event: str = ""
    status: DecisionStatus = "RECOMMENDED"
    autonomy_level: AutonomyLevel = "L2"
    recommended_option_id: str | None = None
    chosen_option_id: str | None = None
    approval_task_id: str | None = None
    approval_status: str = "not_submitted"  # not_submitted | pending | approved | rejected
    owner_key: str | None = None
    run_id: str | None = None
    manifest_hash: str | None = None
    request: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] = Field(default_factory=dict)
    outcome: dict[str, Any] | None = None
    created_at: str = Field(default_factory=utc_iso)
    updated_at: str = Field(default_factory=utc_iso)


# ---------------------------------------------------------------------------
# 路径 A：假设推演工作表（Hypothesis Worksheet）
# ---------------------------------------------------------------------------


class Parameter(BaseModel):
    """假设推演工作表中的单个参数：强制区分 `measured`（实测）与 `assumption`（假设）。"""

    key: str
    label: str
    unit: str = ""
    value: float
    provenance: Literal["measured", "assumption"]
    source: str = ""  # measured: 查询或口径引用；assumption: "AI 建议值" | "用户填写"
    range: tuple[float, float]
    dimension: DimensionKind = "unknown"
    note: str = ""
    evidence_grade: CausalGrade = "explicit_assumption"
    evidence_source: str | None = None
    distribution: dict[str, Any] | None = None
    distribution_source: DistributionSourceKind = "ai_assumption"
    distribution_note: str = ""

    def resolved_dimension(self) -> DimensionKind:
        if self.dimension != "unknown":
            return self.dimension
        return infer_dimension(unit=self.unit, key=self.key, label=self.label)


class WorksheetObjective(BaseModel):
    """假设推演工作表中的显式优化目标（支持越大越好 / 越小越好及多目标权重）。"""

    key: str
    label: str
    unit: str = ""
    direction: Literal["maximize", "minimize"] = "maximize"
    weight: float = Field(default=1.0, ge=0.0)


class OptionFeasibility(BaseModel):
    """单个候选方案在硬约束下的可行性校验结果。"""

    feasible: bool = True
    violations: list[str] = Field(default_factory=list)


class PlausibilityFinding(BaseModel):
    """按量纲与领域挂载的合理性审查告警条目。"""

    rule_pack: str
    code: str
    severity: Literal["info", "warning", "error"] = "warning"
    option_id: str | None = None
    metric_key: str | None = None
    message: str


class WorksheetBuildFailure(BaseModel):
    """模型构建工作表失败时的结构化诊断记录（供页面提示、重试与服务端排查）。"""

    stage: Literal["initial_generate", "repair_retry", "validation", "unexpected"] = "initial_generate"
    reason: str
    retryable: bool = True
    model_id: str | None = None
    failed_at: str = Field(default_factory=utc_iso)
    elapsed_ms: int | None = None
    draft_excerpt: str | None = None


class Worksheet(BaseModel):
    """路径 A：开放式目标或无受管模型问题对应的通用假设推演工作表（先定目标与约束，不限商业场景）。"""

    worksheet_id: str
    problem: str
    source_problem: str = ""
    build_status: Literal["ready", "failed"] = "ready"
    build_failure: WorksheetBuildFailure | None = None
    template_mode: bool = False
    turn_id: str | None = None
    turn_summary: dict[str, Any] | None = None
    parameters: list[Parameter] = Field(default_factory=list)
    unused_measured_parameters: list[Parameter] = Field(default_factory=list)
    options: list[OptionDef] = Field(default_factory=list)  # 2~4 个方案，必须含「维持现状」基线
    formulas: dict[str, str] = Field(default_factory=dict)  # 经 AST 与量纲校验
    objectives: list[WorksheetObjective] = Field(default_factory=list)
    hard_constraints: list[str] = Field(default_factory=list)
    part_of: dict[str, list[str]] = Field(default_factory=dict)
    ranking_mode: RankingMode = "weighted"
    problem_shape: Literal["compare_options", "combinatorial"] = "compare_options"
    degraded_from_combinatorial: bool = False
    outcome_key: str = "net_value_cny"
    ui_metrics: list[UiMetricSpec] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    generated_by: Literal["llm", "deterministic"] = "deterministic"
    promoted_model_id: str | None = None
    owner_key: str | None = None
    created_at: str = Field(default_factory=utc_iso)
    updated_at: str = Field(default_factory=utc_iso)

    @model_validator(mode="after")
    def _ensure_objectives_compat(self) -> "Worksheet":
        """零迁移兼容旧工作表：若为 ready 且未存 `objectives`，自动由 `outcome_key` 与 `ui_metrics` 补齐。"""
        if not self.source_problem:
            self.source_problem = self.problem
        if self.build_status == "failed":
            return self
        if not self.objectives:
            eff_key = self.outcome_key
            if self.formulas and eff_key not in self.formulas:
                eff_key = next(iter(self.formulas.keys()))
            meta = next((m for m in self.ui_metrics if m.key == eff_key), None)
            if eff_key:
                self.objectives = [
                    WorksheetObjective(
                        key=eff_key,
                        label=meta.label if meta else eff_key,
                        unit=meta.unit if meta else "",
                        direction=meta.direction if meta else "maximize",
                        weight=1.0,
                    )
                ]
        if self.objectives:
            # 保留 outcome_key 一版本兼容：始终与主目标一致
            primary = max(self.objectives, key=lambda o: o.weight)
            if not self.outcome_key or self.outcome_key not in {o.key for o in self.objectives}:
                self.outcome_key = primary.key
        return self


class TornadoBar(BaseModel):
    """单因素敏感性（龙卷风图）条目：某个参数在其区间上下界变动时对主目标的影响幅度。"""

    param_key: str
    param_label: str
    unit: str = ""
    provenance: Literal["measured", "assumption"]
    low_value: float
    high_value: float
    low_outcome: float
    high_outcome: float
    spread: float
    flips_winner: bool = False
    winner_at_low: str = ""
    winner_at_high: str = ""


class BreakEven(BaseModel):
    """盈亏平衡或方案间排序翻转临界点说明。"""

    param_key: str
    param_label: str
    unit: str = ""
    option_id: str
    vs_option_id: str
    threshold: float
    direction: Literal["above", "below"] = "above"
    kind: Literal["vs_baseline", "rank_flip"] = "vs_baseline"
    summary: str = ""


class ExploreResult(BaseModel):
    """路径 A 同步确定性推演结果（毫秒级返回，无蒙特卡洛、无审批写回）。"""

    worksheet_id: str
    build_status: Literal["ready", "failed"] = "ready"
    template_mode: bool = False
    outcome_key: str
    outcome_label: str = ""
    outcome_unit: str = ""
    outcome_direction: Literal["maximize", "minimize"] = "maximize"
    objectives: list[WorksheetObjective] = Field(default_factory=list)
    ranking_mode: RankingMode = "weighted"
    per_option: dict[str, dict[str, float]] = Field(default_factory=dict)
    feasibility: dict[str, OptionFeasibility] = Field(default_factory=dict)
    scores: dict[str, float | None] = Field(default_factory=dict)
    pareto_option_ids: list[str] = Field(default_factory=list)
    best_option_id: str | None = None
    baseline_option_id: str | None = None
    no_feasible_option: bool = False
    no_feasible_improvement: bool = False
    tornado: list[TornadoBar] = Field(default_factory=list)
    break_even: list[BreakEven] = Field(default_factory=list)
    decisive_assumptions: list[dict[str, Any]] = Field(default_factory=list)
    plausibility_findings: list[PlausibilityFinding] = Field(default_factory=list)
    unused_measured_keys: list[str] = Field(default_factory=list)
    economic_warnings: list[str] = Field(default_factory=list)


class WorksheetSimulationResult(BaseModel):
    """路径 A 工作表概率蒙特卡洛模拟结果（固定种子可复现，参数按独立假设抽样）。"""

    worksheet_id: str
    trials: int
    seed: int = 42
    elapsed_ms: int = 0
    outcome_key: str
    outcome_label: str = ""
    outcome_unit: str = ""
    outcome_direction: Literal["maximize", "minimize"] = "maximize"
    ranking_mode: RankingMode = "weighted"
    win_probability_by_option: dict[str, float] = Field(default_factory=dict)
    breach_probability_by_option: dict[str, float] = Field(default_factory=dict)
    percentiles_by_option: dict[str, dict[str, float]] = Field(default_factory=dict)
    perturbed_parameters: list[dict[str, Any]] = Field(default_factory=list)
    ai_assumption_param_count: int = 0
    history_param_count: int = 0
    forecast_param_count: int = 0
    assumptions_note: str = "参数之间按相互独立处理；分布来自假设区间，不是实测分布。"


__all__ = [
    "BreakEven",
    "DecisionModel",
    "DecisionRecord",
    "ExploreResult",
    "FactDef",
    "FactRoleKind",
    "OptionDef",
    "OptionFeasibility",
    "Parameter",
    "PlausibilityFinding",
    "PolicyDef",
    "ProblemShape",
    "RankingMode",
    "SimulationDistribution",
    "SimulationSpec",
    "TornadoBar",
    "UiMetricSpec",
    "Worksheet",
    "WorksheetBuildFailure",
    "WorksheetObjective",
    "WorksheetSimulationResult",
]
