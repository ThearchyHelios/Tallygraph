"""Local implementation choices. Publish only closed, explicitly reviewed mappings."""
from __future__ import annotations

from datetime import date, time
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, PrivateAttr, model_validator

from ..contracts import Constraint, Contract, Key, Label, Member, Period, Purpose, number
from .model import ModelRevision

Column = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[\p{L}_][\p{L}\p{N}_$ #%-]*$")]
Table = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[\p{L}_][\p{L}\p{N}_$ #%-]*(\.[\p{L}_][\p{L}\p{N}_$ #%-]*)?$")]


class Calendar(Contract):
    zone: Label = "Asia/Shanghai"
    cutoff: time = time(0)
    shifts: dict[Member, time] = Field(default_factory=dict, max_length=48)
    exceptions: dict[date, time] = Field(default_factory=dict, max_length=500)
    closed_through: date | None = None
    require_closed: bool = False

    @model_validator(mode="after")
    def valid(self) -> Self:
        try:
            ZoneInfo(self.zone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("需要可识别的业务时区。") from exc
        if self.require_closed and not self.closed_through:
            raise ValueError("要求闭账的口径需附已确认的最后业务日。")
        if any(t.tzinfo for t in [self.cutoff, *self.shifts.values(), *self.exceptions.values()]):
            raise ValueError("切日、班次使用业务时区的本地时刻。")
        if self.shifts and (len(set(self.shifts.values())) != len(self.shifts) or
                            self.cutoff not in self.shifts.values()):
            raise ValueError("班次开始时刻应唯一，且包含切日时刻。")
        return self


class Mapping(Contract):
    source_value: Member
    member_id: Member
    label: Label
    parent: Member | None = None
    valid: Period | None = None


class Role(Contract):
    column: Column | None = None
    parent_column: Column | None = None
    fixed: Member | None = None
    derive_shift: bool = False
    mapping: list[Mapping] = Field(default_factory=list, max_length=10000)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if sum(map(bool, [self.column, self.fixed, self.derive_shift])) != 1:
            raise ValueError("角色需明确按列、常量或班次日历映射。")
        if (self.mapping or self.parent_column) and not self.column:
            raise ValueError("成员映射需要源列。")
        if any(bool(m.parent) != bool(self.parent_column) for m in self.mapping):
            raise ValueError("成员和父级键的映射不完整。")
        return self


class TableRef(Contract):
    source_id: Member
    table: Table
    snapshot_id: Member | None = None


class Predicate(Contract):
    """Restricted source predicate. No SQL text is accepted in release inputs."""
    column: Column
    op: Literal["eq", "ne", "lt", "le", "gt", "ge", "in", "not_in", "is_null", "present"]
    values: list[str | int | bool] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def valid(self) -> Self:
        size = len(self.values)
        if self.op in ("is_null", "present"):
            ok = size == 0
        elif self.op in ("in", "not_in"):
            ok = size > 0
        else:
            ok = size == 1
        if not ok:
            raise ValueError("过滤操作缺少取值或取值数量不符。")
        return self


DateKind = Literal["business_date", "local_time", "instant"]
TimeKind = Literal["local_time", "instant"]


class FactBinding(TableRef):
    # Installed from the enclosing approved calendar. Never accepted from an independent query.
    _calendar: Calendar | None = PrivateAttr(default=None)
    date_column: Column
    date_kind: DateKind = "business_date"
    key: list[Column] = Field(default_factory=list, max_length=10)
    revision: Column | None = None
    tie_breaker: Column | None = None
    cancelled: Column | None = None
    known_at: Column | None = None
    known_at_kind: TimeKind | None = Field(default=None, exclude_if=lambda v: v is None)
    roles: dict[Key, Role] = Field(default_factory=dict)
    fields: dict[Key, Column] = Field(default_factory=dict)
    predicates: list[Predicate] = Field(default_factory=list, max_length=64)
    # Upstream attestation or key-level completeness within the actual RLS domain.
    proof: str = Field(default="", max_length=1000)


class DayBinding(FactBinding):
    """Only Program.links can lower a roster or detail keyed by (business day, keys)."""
    _physical: dict[str, str] = PrivateAttr(default_factory=dict)


class LegacyMetric(Contract):
    id: Member
    revision: int = Field(ge=1)
    definition_hash: Member


class Tables(Contract):
    kind: Literal["tables"] = "tables"
    key: Key = "native"
    facts: dict[Key, FactBinding]
    native_metric: LegacyMetric | None = None
    # Multi-source snapshots need a business reconciliation basis, not just a job timestamp.
    consistency_basis: str = Field(default="", max_length=500)


class Workflow(Contract):
    kind: Literal["workflow"]
    key: Key = "workflow"
    workflow_id: Member
    version: int = Field(ge=1)
    publication_id: Member
    manifest: Member
    card_id: Member
    metric_id: Member
    start_input: Key
    end_input: Key | None = None
    end_inclusive: bool = False
    inputs: dict[Key, str | int | bool] = Field(default_factory=dict)
    filters: dict[Key, Key] = Field(default_factory=dict)
    divisor: Literal[1, 100] = 1
    equivalence: Label

    @model_validator(mode="after")
    def disjoint(self) -> Self:
        keys = [self.start_input, *self.inputs, *self.filters.values()]
        if self.end_input:
            keys.append(self.end_input)
        if len(set(keys)) != len(keys):
            raise ValueError("工作流日期、维度与固定输入不可相互覆盖。")
        return self


class EvidenceBinding(TableRef):
    _calendar: Calendar | None = PrivateAttr(default=None)
    time_kind: TimeKind | None = Field(default=None, exclude_if=lambda v: v is None)
    role: Literal["event", "window", "response"] = "event"
    accepted: list[Member] = Field(default_factory=list, max_length=40)
    subject: Column
    asset: Column | None = None
    event_id: Column
    start: Column
    end: Column
    known_at: Column
    status: Column
    origin: Column | None = None
    revision: Column | None = None
    cancelled: Column | None = None
    proof: Label
    coverage: Period | None = None
    late_minutes: int | None = Field(default=None, ge=0, le=525600)

    @model_validator(mode="after")
    def typed(self) -> Self:
        if self.role != "event" and not (self.asset and self.accepted):
            raise ValueError("作业窗口和替代记录须明确设备列与有效状态。")
        if self.role == "event" and self.accepted:
            raise ValueError("事件状态的支持和反证方向统一由假设定义。")
        if self.cancelled and not self.revision:
            raise ValueError("调查记录的撤销需要完整版本顺序。")
        return self


class InquiryScope(Contract):
    """An independent, explicitly approved case. Never inferred from a naked object ID."""
    label: Label
    hypothesis: Key
    subject: Member
    asset: Member | None = None
    start: AwareDatetime
    end: AwareDatetime
    authority: Label

    @model_validator(mode="after")
    def window(self) -> Self:
        if self.start >= self.end or (self.end - self.start).days > 366:
            raise ValueError("请核对单点调查授权的起止时间。")
        return self


class ApprovedReference(Contract):
    kind: Literal["target", "statistical", "forecast", "scenario"]
    label: Label
    revision: Label
    authority: Label
    period: Period
    filters: list[Constraint] = Field(default_factory=list)
    unit: str = Field(max_length=40)
    value: str
    generated_at: AwareDatetime | None = None
    method_version: Label | None = None
    inputs: list[Label] = Field(default_factory=list, max_length=500)
    exclusions: str | None = Field(default=None, max_length=2000)
    parameters: dict[Key, str] = Field(default_factory=dict)
    uncertainty: Label | None = None

    @model_validator(mode="after")
    def basis(self) -> Self:
        number(self.value)
        if self.kind != "target":
            if not self.generated_at or not self.method_version or not self.inputs:
                raise ValueError("统计、预测、情景参照必须带计算时刻、方法版本与实际输入。")
            if self.kind == "statistical" and self.exclusions is None:
                raise ValueError("统计基线须记录排除规则和实际排除项。")
            if self.kind in ("forecast", "scenario") and not self.uncertainty:
                raise ValueError("预测和情景须说明不确定性。")
        return self


class BindingRevision(Contract):
    space_id: Key = "workspace"
    key: Key = "default"
    basis: Label
    calendar: Calendar = Field(default_factory=Calendar)
    valid: Period | None = None
    implementations: list[Annotated[Tables | Workflow, Field(discriminator="kind")]] = Field(
        min_length=1, max_length=12)
    references: dict[Key, ApprovedReference] = Field(default_factory=dict, max_length=200)
    evidence: dict[Key, list[EvidenceBinding]] = Field(default_factory=dict)
    inquiry_scopes: dict[Key, InquiryScope] = Field(default_factory=dict, max_length=200)
    uses: list[Purpose] = Field(default_factory=lambda: ["explore", "report"])
    readers: list[Member] = Field(default_factory=list, max_length=500)
    reader_groups: list[Member] = Field(default_factory=list, max_length=200)
    retention_days: int = Field(default=365, ge=1, le=3650)

    @model_validator(mode="after")
    def clocks(self) -> Self:
        explicit = "zone" in self.calendar.model_fields_set
        for path in self.implementations:
            if isinstance(path, Tables):
                for link in path.facts.values():
                    if link.known_at_kind and not link.known_at:
                        raise ValueError("知识时点转换需要对应的来源列。")
                    if link.date_kind != "business_date" or link.known_at_kind:
                        if not explicit:
                            raise ValueError("时间戳转换须同时明确业务日历时区。")
                        link._calendar = self.calendar
                    if len(set(link.key)) != len(link.key):
                        raise ValueError("计入键列不得重复。")
        for links in self.evidence.values():
            for item in links:
                if item.time_kind:
                    if not explicit:
                        raise ValueError("事件时间戳须明确业务日历时区。")
                    item._calendar = self.calendar
        return self


class Definition(Contract):
    model: ModelRevision
    binding: BindingRevision

    @model_validator(mode="after")
    def compatible(self) -> Self:
        m, b = self.model, self.binding
        keys = [p.key for p in b.implementations]
        if not b.uses or len(keys) != len(set(keys)):
            raise ValueError("用途不能为空，每条实施路径须有唯一的标识。")
        if not b.evidence.keys() <= m.hypotheses.keys() or any(not 1 <= len(v) <= 8 for v in b.evidence.values()):
            raise ValueError("每组调查来源应指向同一口径上的调查假设，且不超过八项。")
        for key, links in b.evidence.items():
            if not any(link.role == "event" for link in links):
                raise ValueError("调查至少需要一种可区分假设的事件来源。")
            if any(link.role != "event" for link in links):
                if m.hypotheses[key].mode != "interval" or not all(link.asset for link in links):
                    raise ValueError("核对排产或替代措施时，所有记录必须有统一的对象身份与时间区间。")
        for case in b.inquiry_scopes.values():
            if case.hypothesis not in b.evidence or "investigation" not in b.uses:
                raise ValueError("单点调查授权缺少获批的假设、取证入口或用途。")
            if case.asset and not all(link.asset for link in b.evidence[case.hypothesis]):
                raise ValueError("限定设备的调查不能使用缺少对应设备身份的来源。")
        for ref in b.references.values():
            if ref.unit != m.unit or any(f.dimension not in m.dimensions for f in ref.filters):
                raise ValueError("批准参照与口径的单位或范围不一致。")
        for p in b.implementations:
            if isinstance(p, Workflow):
                if not p.filters.keys() <= m.dimensions.keys():
                    raise ValueError("工作流引用了未知业务维度。")
                continue
            if m.scalar or p.facts.keys() != m.facts.keys():
                raise ValueError("请为所有业务事实提供对应的物理来源。")
            for key, link in p.facts.items():
                fact = m.facts[key]
                expected = {k for k, v in m.measures.items() if v.fact == key and v.state != "count"}
                if link.fields.keys() != expected:
                    raise ValueError(f"{key} 的基础量映射不完整或有多余项。")
                if not link.roles.keys() <= m.dimensions.keys() or not fact.population.keys() <= link.roles.keys():
                    raise ValueError(f"核对 {key} 的维度映射及固定总体。")
                if any(role.derive_shift for role in link.roles.values()) and (
                    not b.calendar.shifts or link.date_kind == "business_date"
                ):
                    raise ValueError("派生班次需要实际发生时刻及班次日历。")
                if fact.revision in ("unique", "latest", "increments") and not link.key:
                    raise ValueError(f"{key} 缺少计入键。")
                if (fact.revision in ("latest", "increments")) != bool(link.revision):
                    raise ValueError(f"{key} 的修订顺序与修订列不匹配。")
                if link.tie_breaker and not link.revision or link.cancelled and fact.revision != "latest":
                    raise ValueError("需要最新修订规则才能判定撤销。")
                if fact.revision == "effective_view" and not link.proof:
                    raise ValueError(f"{key} 缺少上游生效视图的依据。")
        return self
