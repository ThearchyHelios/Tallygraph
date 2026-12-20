"""统一企业决策模型与假设推演工作表数据结构（纯内核，零 `app.*` 依赖）。

本模块取代原先分散在 `methods.py`、`universal.py`、`composer.py` 模板、`blueprints.py`
与前端预设里的 5 套重复定义，统一收敛为两套清晰契约：
- 路径 A（探索式假设推演）：`Parameter` / `Worksheet` / `TornadoBar` / `BreakEven` / `ExploreResult`
- 路径 B（受管企业决策）：`FactDef` / `OptionDef` / `SimulationSpec` / `DecisionModel` / `DecisionRecord`
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from agentlab_harness.decision.schema import AutonomyLevel, DecisionStatus, ObjectiveSpec, utc_iso
from agentlab_harness.decision.semantics import DimensionKind, infer_dimension


class FactDef(BaseModel):
    """受管决策模型的业务事实输入项定义。"""

    key: str
    label: str
    unit: str = ""
    dimension: DimensionKind = "unknown"
    binding: str | None = None  # metric://... | sql://... | caliber://... ; None 表示待人工填写
    default: float | str | None = None
    required: bool = True
    is_percent: bool = False
    value_type: Literal["number", "integer", "percent", "string"] = "number"
    min: float | None = None
    max: float | None = None
    step: float | None = None
    hint: str = ""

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


class OptionDef(BaseModel):
    """候选行动方案定义（含杠杆参数与显式权衡说明）。"""

    option_id: str
    summary: str
    is_baseline: bool = False
    levers: dict[str, float] = Field(default_factory=dict)
    formulas: dict[str, str] = Field(default_factory=dict)
    trade_offs: list[str] = Field(default_factory=list)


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
    """受管模型声明的蒙特卡洛模拟配置（默认 2,000 次；模型未声明则不执行蒙特卡洛）。"""

    trials: int = Field(default=2000, ge=100, le=20000)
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
    hard_constraints: list[str] = Field(default_factory=list)
    policy: dict[str, float] = Field(default_factory=dict)
    policy_defs: list[PolicyDef] = Field(default_factory=list)
    default_assumptions: dict[str, float] = Field(default_factory=dict)
    l3_guardrails: list[str] = Field(default_factory=list)
    simulation: SimulationSpec | None = None
    approver_role: str = "业务负责人审批"
    default_autonomy: AutonomyLevel = "L2"
    freshness_ttl_seconds: int = 1800
    ttl_seconds: int = 14400
    golden_cases: list[dict[str, Any]] = Field(default_factory=list)
    source: Literal["builtin", "custom", "promoted"] = "custom"
    bound_metrics: list[str] = Field(default_factory=list)
    bound_entities: list[str] = Field(default_factory=list)
    promoted_from_worksheet_id: str | None = None
    created_by: str | None = None
    created_at: str = Field(default_factory=utc_iso)
    updated_at: str = Field(default_factory=utc_iso)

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
            "default_autonomy": self.default_autonomy,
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

    def resolved_dimension(self) -> DimensionKind:
        if self.dimension != "unknown":
            return self.dimension
        return infer_dimension(unit=self.unit, key=self.key, label=self.label)


class Worksheet(BaseModel):
    """路径 A：开放式目标或无受管模型问题对应的轻量假设推演工作表。"""

    worksheet_id: str
    problem: str
    turn_id: str | None = None
    turn_summary: dict[str, Any] | None = None
    parameters: list[Parameter] = Field(default_factory=list)
    options: list[OptionDef] = Field(default_factory=list)  # 2~3 个方案，必须含「维持现状」基线
    formulas: dict[str, str] = Field(default_factory=dict)  # 经 AST 与量纲校验
    outcome_key: str = "net_value_cny"
    ui_metrics: list[UiMetricSpec] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    generated_by: Literal["llm", "deterministic"] = "deterministic"
    promoted_model_id: str | None = None
    owner_key: str | None = None
    created_at: str = Field(default_factory=utc_iso)
    updated_at: str = Field(default_factory=utc_iso)


class TornadoBar(BaseModel):
    """单因素敏感性（龙卷风图）条目：某个参数在其区间上下界变动时对最优结果的影响幅度。"""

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
    """盈亏平衡/排序翻转临界点说明。"""

    param_key: str
    param_label: str
    unit: str = ""
    option_id: str
    vs_option_id: str
    threshold: float
    direction: Literal["above", "below"] = "above"
    summary: str = ""


class ExploreResult(BaseModel):
    """路径 A 同步确定性推演结果（毫秒级返回，无蒙特卡洛、无审批写回）。"""

    worksheet_id: str
    outcome_key: str
    outcome_label: str = ""
    outcome_unit: str = ""
    per_option: dict[str, dict[str, float]] = Field(default_factory=dict)
    best_option_id: str | None = None
    baseline_option_id: str | None = None
    tornado: list[TornadoBar] = Field(default_factory=list)
    break_even: list[BreakEven] = Field(default_factory=list)
    decisive_assumptions: list[dict[str, Any]] = Field(default_factory=list)
    economic_warnings: list[str] = Field(default_factory=list)


__all__ = [
    "BreakEven",
    "DecisionModel",
    "DecisionRecord",
    "ExploreResult",
    "FactDef",
    "OptionDef",
    "Parameter",
    "PolicyDef",
    "SimulationDistribution",
    "SimulationSpec",
    "TornadoBar",
    "UiMetricSpec",
    "Worksheet",
]
