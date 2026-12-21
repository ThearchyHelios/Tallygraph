"""决策内核端口协议（Ports）—— 隔离纯决策内核与宿主平台实现。

`agentlab_harness.decision` 绝不直接导入 `app.*`。
任何宿主平台（AgentLab 主平台、第三方 Python 服务或独立 CLI）只需实现以下 6 个协议
并通过 `DecisionPorts` 注入即可复用整套决策内核。
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from agentlab_harness.decision.schema import ActionStep, DecisionOption, DecisionOutput, DecisionRequest, EvidenceRef


class GroundedFact(BaseModel):
    """经外部数据源或口径实测得到的单条带证据事实。"""

    key: str
    value: Any
    unit: str = ""
    source: str = ""
    snapshot_time: str = ""
    formula_or_query: str = ""
    artifact_sha256: str | None = None
    claim: str = ""


class MetricInfo(BaseModel):
    """语义指标元数据（供入口判断、参数绑定与前端选择器使用）。"""

    key: str
    name: str
    unit: str = ""
    description: str = ""
    table_name: str = ""
    source_id: str | None = None
    datasource: str | None = None
    aliases: list[str] = Field(default_factory=list)
    decision_role: Literal["outcome_kpi", "control_lever", "observability"] | None = None
    actionable: bool = True
    stats: dict[str, Any] = Field(default_factory=dict)


class ForecastInterval(BaseModel):
    """语义指标的区间预测结果（P10 / P50 / P90，供工作表模拟分布使用）。"""

    metric_key: str
    horizon: int = 1
    p10: float
    p50: float
    p90: float
    mean: float
    std: float
    unit: str = ""
    method: str = "damped_holt"
    note: str = ""


class EntityInfo(BaseModel):
    """标准业务实体元数据。"""

    key: str
    label: str
    description: str = ""
    constraint_count: int = 0
    action_count: int = 0
    source_ids: list[str] = Field(default_factory=list)


class TurnContext(BaseModel):
    """从问数轮次提取的实测背景与查询快照摘要。"""

    turn_id: str
    conversation_id: str = ""
    question: str = ""
    root_question: str = ""
    answer_excerpt: str = ""
    query_count: int = 0
    datasources: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    queries: list[dict[str, Any]] = Field(default_factory=list)
    numeric_highlights: list[dict[str, Any]] = Field(default_factory=list)
    matched_metrics: list[dict[str, Any]] = Field(default_factory=list)
    attribution_summaries: list[dict[str, Any]] = Field(default_factory=list)
    suggestions: dict[str, Any] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)


class TableSample(BaseModel):
    """数据源物理表抽样统计与行样本结果。"""

    datasource: str
    table: str
    sampled_rows: int = 0
    has_catalog: bool = False
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    numeric_columns: dict[str, dict[str, Any]] = Field(default_factory=dict)
    catalog_columns: dict[str, Any] = Field(default_factory=dict)
    primary_column: str | None = None
    primary_label: str = ""
    primary_unit: str = ""
    primary_is_additive: bool = True


class GroundingPayload(BaseModel):
    """事实取证端口返回的结构化结果（与旧 `FactGroundingResult` 同构）。"""

    facts: dict[str, Any] = Field(default_factory=dict)
    fact_timestamps: dict[str, str] = Field(default_factory=dict)
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)
    ontology_hard_constraints: list[str] = Field(default_factory=list)
    ontology_freshness_ttl: int | None = None
    ontology_action_bindings: list[dict[str, Any]] = Field(default_factory=list)
    unresolved_refs: list[dict[str, str]] = Field(default_factory=list)
    catalog_diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    grounded_count: int = 0


@runtime_checkable
class FactSource(Protocol):
    """把 metric://、sql://、entity://、caliber:// 及问数轮次解析为带证据的事实。"""

    async def resolve(
        self,
        refs: list[str],
        *,
        fact_bindings: dict[str, str] | None = None,
        as_of_iso: str | None = None,
        principal: Any = None,
    ) -> GroundingPayload: ...

    async def describe_turn(
        self,
        turn_id: str,
        *,
        principal: Any = None,
    ) -> TurnContext | None: ...

    async def sample_table(
        self,
        datasource: str,
        table: str,
        *,
        limit: int = 300,
        principal: Any = None,
    ) -> TableSample | None: ...


@runtime_checkable
class CatalogPort(Protocol):
    """提供当前主体可见的语义指标、业务实体与历史时序统计。"""

    async def list_metrics(self, *, principal: Any = None) -> list[MetricInfo]: ...

    async def list_entities(self, *, principal: Any = None) -> list[EntityInfo]: ...

    async def get_metric_history(
        self,
        metric_key: str,
        *,
        limit: int = 60,
        principal: Any = None,
    ) -> MetricInfo | None: ...

    async def forecast_metric(
        self,
        metric_key: str,
        *,
        horizon: int = 1,
        principal: Any = None,
    ) -> ForecastInterval | None: ...


@runtime_checkable
class LLMPort(Protocol):
    """结构化 JSON 补全端口；未配置模型或调用失败时返回 `(None, model_id, note)`。"""

    async def complete_json(
        self,
        system: str,
        user: str,
        *,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> tuple[dict[str, Any] | None, str | None, str]: ...


@runtime_checkable
class DecisionRepository(Protocol):
    """决策模型（含版本）、受管决策记录、假设推演工作表的统一持久化端口。"""

    async def get_model(self, model_id: str, version: str | None = None) -> dict[str, Any] | None: ...

    async def list_models(self, *, status: str | None = None) -> list[dict[str, Any]]: ...

    async def save_model(self, model: dict[str, Any]) -> dict[str, Any]: ...

    async def delete_model(self, model_id: str) -> bool: ...

    async def save_record(self, record: dict[str, Any]) -> None: ...

    async def get_record(self, decision_id: str) -> dict[str, Any] | None: ...

    async def list_records(self, **filters: Any) -> list[dict[str, Any]]: ...

    async def save_worksheet(self, worksheet: dict[str, Any]) -> dict[str, Any]: ...

    async def get_worksheet(self, worksheet_id: str) -> dict[str, Any] | None: ...

    async def list_worksheets(self, *, owner_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]: ...


@runtime_checkable
class JobRunner(Protocol):
    """长耗时决策评估任务的提交、查询与取消端口（主平台对接 `platform_jobs`）。"""

    async def submit(
        self,
        kind: str,
        fn: Callable[[Any], Awaitable[Any]],
        *,
        dedupe_key: str,
        owner: str,
        title: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    async def get(self, job_id: str) -> dict[str, Any] | None: ...

    async def cancel(self, job_id: str) -> bool: ...


@runtime_checkable
class ApprovalPort(Protocol):
    """审批待办创建、决策证据封存及可选动作写回（experimental）端口。"""

    async def request_approval(
        self,
        *,
        decision: DecisionOutput,
        option: DecisionOption,
        actor: str,
        title_prefix: str = "决策审批",
        approval_policy: dict[str, Any] | None = None,
        approvers: list[dict[str, Any]] | None = None,
    ) -> str | None: ...

    async def seal_decision(
        self,
        *,
        request: DecisionRequest,
        output: DecisionOutput,
        facts_snapshot: dict[str, Any],
        policy_snapshot: dict[str, Any],
        assumptions_snapshot: dict[str, Any],
        markdown: str,
    ) -> tuple[str | None, str | None, str | None]: ...

    async def dispatch_action_step(
        self,
        *,
        decision: DecisionOutput,
        option_id: str,
        step: ActionStep,
        step_index: int,
        environment: str,
        explicit_idem_key: str | None,
        actor: str,
        idempotency_key: str,
        action_key: str,
        payload_hash: str,
    ) -> dict[str, Any]: ...


NetResolverFn = Callable[[str, bool], Awaitable[tuple[str, Any]]]


@dataclass
class DecisionPorts:
    """聚合决策内核所需的全部外部依赖端口。"""

    fact_source: FactSource
    catalog: CatalogPort
    llm: LLMPort
    repository: DecisionRepository
    jobs: JobRunner
    approval: ApprovalPort
    net_resolver: NetResolverFn | None = None
    principal_provider: Callable[[], Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def current_principal(self) -> Any:
        if self.principal_provider is None:
            return None
        try:
            return self.principal_provider()
        except Exception:  # noqa: BLE001
            return None


_DEFAULT_PORTS: DecisionPorts | None = None
_ACTIVE_PORTS: ContextVar[DecisionPorts | None] = ContextVar("agentlab_decision_ports", default=None)


def set_default_decision_ports(ports: DecisionPorts | None) -> None:
    """由宿主平台在启动时注入默认端口实现；设为 None 时回退本地适配器。"""
    global _DEFAULT_PORTS
    _DEFAULT_PORTS = ports


def get_decision_ports() -> DecisionPorts:
    """解析当前协程上下文或全局默认的决策端口；未显式注入时自动返回本地独立适配器。"""
    scoped = _ACTIVE_PORTS.get()
    if scoped is not None:
        return scoped
    if _DEFAULT_PORTS is not None:
        return _DEFAULT_PORTS
    from agentlab_harness.decision.adapters.local import build_local_ports

    return build_local_ports()


__all__ = [
    "ApprovalPort",
    "CatalogPort",
    "DecisionPorts",
    "DecisionRepository",
    "EntityInfo",
    "FactSource",
    "GroundedFact",
    "GroundingPayload",
    "JobRunner",
    "LLMPort",
    "MetricInfo",
    "NetResolverFn",
    "TableSample",
    "TurnContext",
    "_ACTIVE_PORTS",
    "get_decision_ports",
    "set_default_decision_ports",
]
