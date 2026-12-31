"""Contract 6 (Phase 3 — R1-hardened v3): Cross-Metric DAG, Goal-Driven TAE Planning & Multi-Dim Discovery.

Strictly acyclic Tier-3 contract module (imports only `contracts`, `tsm.binding`, `tsm_ir`, `tse_plan`).
Preserves all Phase 1 (`tae.graph/2.0.0`) and Phase 2 (`tae.graph/2.2.0`) wire shapes & replay bytes.
"""
from __future__ import annotations

import importlib
import re
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from math import prod
from typing import Any, Literal, Protocol, Self, runtime_checkable
from zoneinfo import ZoneInfo

from pydantic import Field, StrictBool, StrictInt, ValidationError, field_validator, model_validator

from ..contracts import Contract, Json, Key, Label, Member, Operation, Period, Refusal, digest, exact, number
from ..tsm.binding import Calendar
from .tse_plan import ExecutionRequestV2, ExecutionResultV2, PushdownDecision
from .tsm_ir import (
    _ASSURANCE_RANK,
    AssuranceLevel,
    BusinessGlossary,
    DefinitionGraph,
    DisplaySpec,
    FormulaNode,
    LiteralStr,
    PredicateExpr,
    ReleaseWrapperV2,
)

EDITION_V3 = "tae.graph/3.0.0"
AnalysisGoalKind = Literal["read", "compare", "locate_drivers", "formula_decompose", "multi_dim_discover", "restate"]
_MAX_METRIC_DAG_DEPTH = 16
_MAX_METRIC_RELEASES = 32
_MAX_DAG_EDGES = (_MAX_METRIC_RELEASES + 1) * 64
_VALID_SIDES = frozenset({"target", "reference", "trial"})
_VALID_PURPOSES = frozenset({"explore", "workflow", "monitor", "report", "investigation", "restate"})
_VALID_DIALECTS = frozenset({"sqlite", "postgres", "mysql", "oracle"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_STRICT_TZ_ISO_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)
_SQLITE_RECEIPT_TZ_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.([0-9]{1,9}))?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)
_NAIVE_ISO_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?$"
)


def _parse_strict_tz_datetime(raw: Any, field_name: str) -> datetime:
    """Reject numeric/bool epochs, naive datetimes, malformed/lossy offsets, sub-microseconds & UTC overflow."""
    if isinstance(raw, (bool, int, float)):
        raise ValueError(f"{field_name} 不接受数值或布尔时间戳，请使用带时区的 ISO 8601 字符串。")
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.endswith("-00:00") or not _STRICT_TZ_ISO_RE.fullmatch(s):
            raise ValueError(f"{field_name} 必须是规范的带整分钟时区偏移的 ISO 8601 时间戳（精确至微秒）。")
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field_name} 不是合法的 ISO 8601 时间戳。") from exc
    else:
        raise ValueError(f"{field_name} 必须是带时区偏移的 ISO 8601 时间戳。")
    offset = dt.utcoffset()
    if offset is None:
        raise ValueError(f"{field_name} 必须携带显式时区偏移。")
    if offset.microseconds != 0 or int(offset.total_seconds()) % 60 != 0:
        raise ValueError(f"{field_name} 的时区偏移必须为整分钟（禁止亚分钟损耗偏移）。")
    try:
        dt.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} 转换为 UTC 时溢出或超出合法范围。") from exc
    return dt


def _localize_wall_utc(wall: datetime, cal: Calendar, field_name: str) -> datetime:
    zone = ZoneInfo(cal.zone)
    local = wall.replace(tzinfo=zone, fold=0)
    try:
        utc = local.astimezone(UTC)
        roundtrip = utc.astimezone(zone).replace(tzinfo=None)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} 超出合法 UTC 范围。") from exc
    if local.utcoffset() != local.replace(fold=1).utcoffset() or roundtrip != wall:
        raise ValueError(f"{field_name} 存在跳时或重复本地时刻。")
    return utc


def _calendar_cut_utc(day: date, cal: Calendar) -> datetime:
    wall = datetime.combine(day, cal.exceptions.get(day, cal.cutoff))
    return _localize_wall_utc(wall, cal, "业务日历切点")


_DATE_TYPE_RE = re.compile(r"^DATE$")
_TIMESTAMP_TYPE_RE = re.compile(
    r"^(?:TIMESTAMP(?:\([0-6]\))?(?: WITH(?:OUT)? TIME ZONE)?|TIMESTAMPTZ(?:\([0-6]\))?|DATETIME(?:\([0-6]\))?)$"
)
_PG_INSTANT_RE = re.compile(r"^(?:TIMESTAMPTZ(?:\([0-6]\))?|TIMESTAMP(?:\([0-6]\))? WITH TIME ZONE)$")
_MYSQL_INSTANT_RE = re.compile(r"^TIMESTAMP(?:\([0-6]\))?$")


def _sql_storage_family(sql_type: str) -> str:
    spec = " ".join((sql_type or "").upper().split())
    if _DATE_TYPE_RE.fullmatch(spec):
        return "date"
    if _TIMESTAMP_TYPE_RE.fullmatch(spec):
        return "timestamp"
    return "other"


def _is_native_instant(dialect: str, sql_type: str) -> bool:
    spec = " ".join((sql_type or "").upper().split())
    if dialect == "mysql":
        return bool(_MYSQL_INSTANT_RE.fullmatch(spec))
    if dialect == "postgres":
        return bool(_PG_INSTANT_RE.fullmatch(spec))
    return False


def local_fact_subgraph(graph: DefinitionGraph) -> DefinitionGraph:
    """Derive a bounded, shallow (depth <= 2), dimensionless pure-local fact subgraph for hybrid releases."""
    if not graph.facts:
        raise ValueError("纯复合或纯标量定义图不包含局部事实，无法构建 local_fact_subgraph。")
    oids = sorted(graph.operands)
    if not oids:
        raise ValueError("包含局部事实的定义图必须至少包含一个局部操作数。")
    dimless_terms = {
        tid: term.model_copy(update={"unit": ""})
        for tid, term in graph.glossary.terms.items()
    }
    dimless_operands = {
        oid: op.model_copy(update={"unit": ""})
        for oid, op in graph.operands.items()
    }
    formulas: dict[str, FormulaNode] = {}
    if len(oids) == 1:
        output = oids[0]
    else:
        used = set(oids)
        counter = 0

        def _alloc_id() -> str:
            nonlocal counter
            while True:
                cand = f"la{counter}"
                counter += 1
                if cand not in used:
                    used.add(cand)
                    return cand

        level_nodes = list(oids)
        while len(level_nodes) > 1:
            next_level: list[str] = []
            for idx in range(0, len(level_nodes), 12):
                chunk = level_nodes[idx : idx + 12]
                if len(chunk) == 1:
                    next_level.append(chunk[0])
                else:
                    nid = _alloc_id()
                    formulas[nid] = FormulaNode(
                        node_id=nid,
                        label="局部操作数汇总",
                        op="add",
                        inputs=chunk,
                        unit="",
                    )
                    next_level.append(nid)
            level_nodes = next_level
        output = level_nodes[0]
    return DefinitionGraph(
        lifecycle=graph.lifecycle,
        object_id=graph.object_id,
        space_id=graph.space_id,
        name=graph.name,
        owner=graph.owner,
        unit="",
        display_format="number",
        glossary=BusinessGlossary(version=graph.glossary.version, terms=dimless_terms),
        evaluation_scope=graph.evaluation_scope,
        facts=graph.facts,
        operands=dimless_operands,
        formulas=formulas,
        output=output,
        rule_layers=graph.rule_layers,
        assurance=graph.assurance,
        numeric=graph.numeric,
        policy=graph.policy.model_copy(update={"compare": "difference", "ratio": None}),
        binding=graph.binding,
    )


def _parse_control_instant_ns(
    raw: Any, cal: Calendar, dialect: str, sql_type: str, field_name: str
) -> tuple[datetime, int]:
    """Match tse/assurance.py:_verify_watermark losslessly (including 9-digit SQLite TG_CLOSURE keys)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field_name} 必须为非空字符串。")
    s = raw.strip()
    if s.endswith("-00:00"):
        raise ValueError(f"{field_name} 不接受非规范偏移 -00:00。")
    family = _sql_storage_family(sql_type)
    if dialect != "sqlite" and family == "date":
        if not _ISO_DATE_RE.fullmatch(s):
            raise ValueError(f"{field_name} 日期水位必须为 ISO 日期。")
        try:
            next_day = date.fromisoformat(s) + timedelta(days=1)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{field_name} 日期水位超出可核对范围。") from exc
        return _calendar_cut_utc(next_day, cal), 0
    if dialect == "sqlite":
        if _ISO_DATE_RE.fullmatch(s):
            try:
                next_day = date.fromisoformat(s) + timedelta(days=1)
            except (ValueError, OverflowError) as exc:
                raise ValueError(f"{field_name} 日期水位超出可核对范围。") from exc
            return _calendar_cut_utc(next_day, cal), 0
        m = _SQLITE_RECEIPT_TZ_RE.fullmatch(s)
        if not m:
            raise ValueError(f"{field_name} 不是合法的 SQLite 带偏移水位时间戳。")
        frac = m.group(1) or ""
        nanos = int(frac.ljust(9, "0")[6:]) if frac else 0
        trimmed = re.sub(r"(\.[0-9]{6})[0-9]{1,3}", r"\1", s)
        return _parse_strict_tz_datetime(trimmed, field_name).astimezone(UTC), nanos
    # Non-SQLite timestamp/datetime
    native_abs = _is_native_instant(dialect, sql_type)
    if dialect == "postgres" and native_abs:
        if not _STRICT_TZ_ISO_RE.fullmatch(s):
            raise ValueError(f"{field_name} PostgreSQL TIMESTAMPTZ 水位必须携带显式时区偏移。")
        return _parse_strict_tz_datetime(s, field_name).astimezone(UTC), 0
    if _STRICT_TZ_ISO_RE.fullmatch(s):
        return _parse_strict_tz_datetime(s, field_name).astimezone(UTC), 0
    if _NAIVE_ISO_RE.fullmatch(s):
        try:
            naive = datetime.fromisoformat(s)
        except ValueError as exc:
            raise ValueError(f"{field_name} 不是合法的原生时间戳。") from exc
        if native_abs:
            # MySQL TIMESTAMP returns UTC naive string from verified UTC session
            return naive.replace(tzinfo=UTC), 0
        # PostgreSQL TIMESTAMP WITHOUT TIME ZONE & MySQL DATETIME are business-calendar wall times
        return _localize_wall_utc(naive, cal, field_name), 0
    raise ValueError(f"{field_name} 不是受支持的水位时间格式。")


def _metric_dag_digest(
    parent_release: ReleaseWrapperV2,
    resolved_releases: dict[str, ReleaseWrapperV2],
    topological_releases: list[str],
) -> str:
    return digest([
        [parent_release.release_id, parent_release.fingerprint, digest(parent_release.definition.wire())],
        *[
            [rid, resolved_releases[rid].fingerprint, digest(resolved_releases[rid].definition.wire())]
            for rid in topological_releases
        ],
    ])


def _unit_map(unit: str) -> dict[str, int]:
    cleaned = unit.strip()
    return {cleaned: 1} if cleaned else {}


def _combine_unit_maps(op: str, maps: list[dict[str, int]]) -> dict[str, int]:
    if op == "multiply":
        out: dict[str, int] = {}
        for m in maps:
            for k, v in m.items():
                out[k] = out.get(k, 0) + v
        return {k: v for k, v in out.items() if v}
    if op == "divide":
        out = dict(maps[0])
        for k, v in maps[1].items():
            out[k] = out.get(k, 0) - v
        return {k: v for k, v in out.items() if v}
    return dict(maps[0]) if maps else {}


def _expected_release_source_map(rel: ReleaseWrapperV2) -> dict[str, str | None]:
    """Mirror tse/planning.py:v2_source_requirements exactly (facts, relations, rosters, batch controls or workflow)."""
    g = rel.definition
    if g.scalar_only:
        if g.binding.workflow is not None:
            return {f"workflow:{g.binding.workflow.workflow_id}": g.binding.workflow.manifest_digest}
        return {}
    pins: dict[str, str | None] = {}
    bindings = [g.binding.facts[fid] for fid in sorted(g.facts)]
    sources: list[tuple[str, str | None]] = [(ref.source_id, ref.snapshot_id) for ref in [*bindings, *g.assurance.effective_rosters()]]
    sources.extend((ctrl.source_id, None) for ctrl in g.assurance.batch_controls)
    sources.extend((edge.to_source_id, edge.snapshot_id) for _, edge in sorted(g.binding.relations.items()))
    for sid, fixed in sources:
        if fixed and pins.get(sid) and pins[sid] != fixed:
            raise ValueError(f"发布 {rel.release_id} 同一来源 {sid} 混用了不同固定快照。")
        pins[sid] = fixed or pins.get(sid)
    return pins


def _safe_number(raw: Any, label: str) -> Fraction:
    try:
        val = number(raw)
        exact(val)
        return val
    except (Refusal, TypeError, ValueError) as exc:
        msg = exc.message if isinstance(exc, Refusal) else str(exc)
        raise ValueError(f"{label} 不是合法精确有理数：{msg}") from None


class MetricDependencyPin(Contract):
    """Sealed runtime coordinate & watermark proof keyed by unique transitive `release_id`."""

    release_id: Member
    object_id: Key
    version: StrictInt = Field(ge=1)
    release_fingerprint: str = Field(min_length=16, max_length=128)
    graph_fingerprint: str = Field(min_length=16, max_length=128)
    referenced_nodes: list[str] = Field(min_length=1, max_length=_MAX_DAG_EDGES)
    unit: str = Field(default="", max_length=40)
    achieved_level: AssuranceLevel
    source_pins: dict[str, str] = Field(min_length=1, max_length=128)
    latest_closed_watermark: datetime | None = None
    parent_total: str

    @field_validator("latest_closed_watermark", mode="before")
    @classmethod
    def _validate_wm(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "latest_closed_watermark")

    @model_validator(mode="after")
    def validate_pin(self) -> Self:
        if len(set(self.referenced_nodes)) != len(self.referenced_nodes):
            raise ValueError(f"依赖发布 {self.release_id} 的 referenced_nodes 不得重复。")
        for ref in self.referenced_nodes:
            if ":" not in ref or not all(part.strip() for part in ref.split(":", 1)):
                raise ValueError(f"referenced_nodes 条目 {ref!r} 须使用限定格式 '<owner_release_id>:<node_id>'。")
        for sid, pin in self.source_pins.items():
            if not sid.strip() or not pin.strip():
                raise ValueError(f"依赖发布 {self.release_id} 包含空 source_pins 键或值。")
        _safe_number(self.parent_total, f"依赖发布 {self.release_id} 的 parent_total")
        return self


class CommonWatermarkClosure(Contract):
    """Cross-source settlement & assurance floor across all unique pinned `metric_ref` releases (and hybrid root local facts)."""

    parent_release_id: Member
    parent_fingerprint: str = Field(min_length=16, max_length=128)
    period: Period
    as_of: datetime | None = None
    calendar: Calendar = Field(default_factory=Calendar)
    dependencies: list[MetricDependencyPin] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    parent_has_local_facts: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    parent_local_watermark: datetime | None = Field(default=None, exclude_if=lambda v: v is None)
    parent_local_achieved_level: AssuranceLevel | None = Field(default=None, exclude_if=lambda v: v is None)
    common_watermark: datetime | None = None
    minimum_achieved_level: AssuranceLevel
    incomplete_watermarks: list[Member] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES + 1)

    @field_validator("as_of", "common_watermark", "parent_local_watermark", mode="before")
    @classmethod
    def _validate_dt(cls, v: Any, info: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, info.field_name)

    @model_validator(mode="after")
    def validate_closure(self) -> Self:
        boundary_utc = _calendar_cut_utc(self.period.end, self.calendar)
        as_of_utc = self.as_of.astimezone(UTC) if self.as_of is not None else None
        seen_rids: set[str] = set()
        for dep in self.dependencies:
            if dep.release_id == self.parent_release_id:
                raise ValueError(f"CommonWatermarkClosure 中父发布 {self.parent_release_id} 不得作为自身依赖出现。")
            if dep.release_id in seen_rids:
                raise ValueError(f"CommonWatermarkClosure 中存在重复依赖发布 {dep.release_id}。")
            seen_rids.add(dep.release_id)
            if dep.latest_closed_watermark is not None:
                wm_utc = dep.latest_closed_watermark.astimezone(UTC)
                if wm_utc < boundary_utc:
                    raise ValueError(
                        f"依赖发布 {dep.release_id} 的闭合水位 {dep.latest_closed_watermark.isoformat()} "
                        f"早于期间截止边界 {boundary_utc.isoformat()}，不能声称该期间已闭合。"
                    )
                if as_of_utc is not None and wm_utc > as_of_utc:
                    raise ValueError(
                        f"依赖发布 {dep.release_id} 的闭合水位晚于知识截止时点 as_of（{as_of_utc.isoformat()}）。"
                    )
        all_levels: list[AssuranceLevel] = [d.achieved_level for d in self.dependencies]
        missing_wm: list[str] = [d.release_id for d in self.dependencies if d.latest_closed_watermark is None]
        closed_wms: list[datetime] = [
            d.latest_closed_watermark.astimezone(UTC)
            for d in self.dependencies
            if d.latest_closed_watermark is not None
        ]
        if not self.parent_has_local_facts:
            if self.parent_local_watermark is not None or self.parent_local_achieved_level is not None:
                raise ValueError("纯复合发布（无局部事实）不得声明 parent_local_watermark 或 parent_local_achieved_level。")
        else:
            if self.parent_local_achieved_level is None:
                raise ValueError("混合复合发布（parent_has_local_facts=True）必须声明 parent_local_achieved_level。")
            all_levels.append(self.parent_local_achieved_level)
            if self.parent_local_watermark is None:
                missing_wm.append(self.parent_release_id)
            else:
                pwm_utc = self.parent_local_watermark.astimezone(UTC)
                if pwm_utc < boundary_utc:
                    raise ValueError(
                        f"混合父发布 {self.parent_release_id} 的局部闭合水位 {self.parent_local_watermark.isoformat()} "
                        f"早于期间截止边界 {boundary_utc.isoformat()}，不能声称该期间已闭合。"
                    )
                if as_of_utc is not None and pwm_utc > as_of_utc:
                    raise ValueError(
                        f"混合父发布 {self.parent_release_id} 的局部闭合水位晚于知识截止时点 as_of（{as_of_utc.isoformat()}）。"
                    )
                closed_wms.append(pwm_utc)
        missing_wm.sort()
        min_rank = min(_ASSURANCE_RANK[lv] for lv in all_levels)
        if _ASSURANCE_RANK[self.minimum_achieved_level] != min_rank:
            raise ValueError("minimum_achieved_level 必须严格等于全部依赖与混合父发布局部事实完整度的最小值。")
        if (
            len(set(self.incomplete_watermarks)) != len(self.incomplete_watermarks)
            or sorted(self.incomplete_watermarks) != missing_wm
        ):
            raise ValueError("incomplete_watermarks 必须无重复且严格匹配缺少闭合水位的发布集合。")
        if missing_wm:
            if self.common_watermark is not None:
                raise ValueError("存在缺少闭合水位的发布时，common_watermark 必须为 None。")
        else:
            earliest = min(closed_wms)
            if self.common_watermark is None or self.common_watermark.astimezone(UTC) != earliest:
                raise ValueError("common_watermark 必须严格等于全图闭合水位的最早 UTC 时点。")
        return self


class LinkedPlayerGroup(Contract):
    """Coupled C07 formula players replaced atomically so Shapley never visits illegal mixed states."""

    group_id: Key
    member_nodes: list[Key] = Field(min_length=1, max_length=16)
    shared_primitives: list[str] = Field(default_factory=list, max_length=32)
    reason: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_members(self) -> Self:
        if len(set(self.member_nodes)) != len(self.member_nodes):
            raise ValueError(f"联动替换组 {self.group_id} 的 member_nodes 不得重复。")
        if len(set(self.shared_primitives)) != len(self.shared_primitives):
            raise ValueError(f"联动替换组 {self.group_id} 的 shared_primitives 不得重复。")
        return self


class MetricDagBundle(Contract):
    """Verified acyclic closure of a composite metric release and all transitive `metric_ref` pins."""

    parent_release: ReleaseWrapperV2
    resolved_releases: dict[Member, ReleaseWrapperV2] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES)
    topological_releases: list[Member] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES)
    release_manifests: dict[Member, Json] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES + 1)
    linked_player_groups: list[LinkedPlayerGroup] = Field(default_factory=list, max_length=32)
    dependency_digest: str = Field(min_length=16, max_length=128)

    def resolved_units(self) -> dict[str, str]:
        """Return resolved canonical unit label per release_id."""
        all_releases: dict[str, ReleaseWrapperV2] = {
            self.parent_release.release_id: self.parent_release,
            **self.resolved_releases,
        }
        unit_labels: dict[str, str] = {}
        for rid in [*self.topological_releases, self.parent_release.release_id]:
            g = all_releases[rid].definition
            if g.scalar_only:
                unit_labels[rid] = g.unit
                continue
            node_labels: dict[str, str] = {}
            for nid in g.topological_order():
                if nid in g.operands:
                    op = g.operands[nid]
                    src_u = g.glossary.terms[op.measure_term].unit if op.measure_term and op.op not in ("count", "distinct") else ""
                    node_labels[nid] = op.unit or src_u
                else:
                    fn = g.formulas[nid]
                    if fn.op == "metric_ref" and fn.metric_ref is not None:
                        node_labels[nid] = fn.unit or unit_labels[fn.metric_ref.release_id]
                    elif fn.op in ("add", "subtract"):
                        in_lbls = {node_labels[c] for c in fn.inputs if node_labels[c]}
                        node_labels[nid] = fn.unit or next(iter(in_lbls), "")
                    else:
                        node_labels[nid] = fn.unit
            unit_labels[rid] = g.unit or node_labels[g.output]
        return unit_labels

    @model_validator(mode="after")
    def validate_dag(self) -> Self:
        parent_def = self.parent_release.definition
        parent_rid = self.parent_release.release_id
        parent_space = self.parent_release.space_id
        if parent_def.space_id != parent_space:
            raise ValueError("父发布的 space_id 与定义图的 space_id 不一致。")
        if parent_rid in self.resolved_releases:
            raise ValueError("resolved_releases 不得包含父发布自身，防止自环。")
        if len(set(self.topological_releases)) != len(self.topological_releases):
            raise ValueError("topological_releases 不得包含重复 release_id。")
        if set(self.topological_releases) != set(self.resolved_releases):
            raise ValueError("topological_releases 必须与 resolved_releases 键集严格一致。")

        all_releases: dict[str, ReleaseWrapperV2] = {parent_rid: self.parent_release, **self.resolved_releases}
        unknown_manifests = sorted(set(self.release_manifests) - set(all_releases))
        if unknown_manifests:
            raise ValueError(f"release_manifests 包含未引用的发布清单：{unknown_manifests}。")

        seen_objects: dict[str, str] = {}
        for rid, rel in all_releases.items():
            if rid != rel.release_id:
                raise ValueError(f"发布键 {rid} 与 release_id {rel.release_id} 不一致。")
            if rel.space_id != parent_space or rel.definition.space_id != parent_space:
                raise ValueError(f"发布 {rid} 的工作空间与父发布 {parent_space} 不一致，禁止跨空间引用。")
            if rel.definition.binding.calendar != parent_def.binding.calendar:
                raise ValueError(f"发布 {rid} 的业务日历与父发布不一致。")
            oid = rel.definition.object_id
            if oid in seen_objects:
                raise ValueError(
                    f"同一业务对象 {oid} 不得在同一依赖图中同时以多个修订出现（{seen_objects[oid]} 与 {rid}）。"
                )
            seen_objects[oid] = rid

            def_wire = rel.definition.wire()
            def_digest = digest(def_wire)
            if rid in self.release_manifests:
                manifest = self.release_manifests[rid]
                if not isinstance(manifest, dict) or digest(manifest) != rel.fingerprint:
                    raise ValueError(f"发布 {rid} 的清单摘要与 release.fingerprint 不匹配。")
                if "definition" not in manifest or digest(manifest["definition"]) != def_digest:
                    raise ValueError(f"发布 {rid} 的定义图规范摘要与已签发清单中的 definition 不一致。")
                m_rid = manifest.get("release_id")
                m_ver = manifest.get("version")
                if m_rid is not None and (type(m_rid) is not str or m_rid != rid):
                    raise ValueError(f"发布 {rid} 的清单 release_id 不一致。")
                if m_ver is not None and (type(m_ver) is not int or m_ver != rel.version):
                    raise ValueError(f"发布 {rid} 的清单 version 不一致。")
            elif rel.fingerprint != def_digest:
                raise ValueError(
                    f"发布 {rid} 缺少受信任清单证明且 fingerprint 不等于 definition 规范摘要，禁止替换定义图。"
                )

        pos = {rid: idx for idx, rid in enumerate(self.topological_releases)}
        depths: dict[str, int] = {}
        unit_maps: dict[str, dict[str, int]] = {}
        unit_labels: dict[str, str] = {}
        direct_edges: dict[str, list[tuple[str, str]]] = {}
        reachable: set[str] = set()

        for rid in [*self.topological_releases, parent_rid]:
            is_parent = rid == parent_rid
            rel = all_releases[rid]
            g = rel.definition
            direct_edges[rid] = []
            if g.scalar_only:
                depths[rid] = 0
                unit_labels[rid] = g.unit
                unit_maps[rid] = _unit_map(g.unit)
                continue

            node_maps: dict[str, dict[str, int]] = {}
            node_labels: dict[str, str] = {}
            max_child_depth = -1

            for nid in g.topological_order():
                if nid in g.operands:
                    op = g.operands[nid]
                    src_u = g.glossary.terms[op.measure_term].unit if op.measure_term and op.op not in ("count", "distinct") else ""
                    if op.unit and src_u and op.unit != src_u:
                        raise ValueError(
                            f"发布 {rid} 的操作数 {nid} 声明单位 {op.unit} 与计量词条单位 {src_u} 冲突，禁止改写单位。"
                        )
                    lbl = op.unit or src_u
                    node_labels[nid] = lbl
                    node_maps[nid] = _unit_map(lbl)
                    continue
                fnode = g.formulas[nid]
                if fnode.op == "constant":
                    node_labels[nid] = fnode.unit
                    node_maps[nid] = _unit_map(fnode.unit)
                elif fnode.op == "metric_ref":
                    ref = fnode.metric_ref
                    assert ref is not None
                    child = self.resolved_releases.get(ref.release_id)
                    if child is None:
                        raise ValueError(f"发布 {rid} 的节点 {nid} 引用了未解析发布 {ref.release_id}。")
                    if (
                        child.definition.object_id != ref.object_id
                        or child.version != ref.version
                        or child.fingerprint != ref.fingerprint
                    ):
                        raise ValueError(f"发布 {rid} 的节点 {nid} 与固定子发布 {ref.release_id} 身份/版本/指纹不匹配。")
                    if not is_parent and pos[ref.release_id] >= pos[rid]:
                        raise ValueError(f"topological_releases 顺序无效：{ref.release_id} 必须位于 {rid} 之前。")
                    if g.lifecycle == "published":
                        if child.definition.lifecycle != "published":
                            raise ValueError(f"已发布指标 {rid} 禁止引用草稿状态子发布 {ref.release_id}。")
                        if (
                            _ASSURANCE_RANK[child.definition.assurance.minimum_publish_level]
                            < _ASSURANCE_RANK[g.assurance.minimum_publish_level]
                        ):
                            raise ValueError(
                                f"已发布指标 {rid} 要求最低 {g.assurance.minimum_publish_level}，"
                                f"子发布 {ref.release_id} 仅为 {child.definition.assurance.minimum_publish_level}。"
                            )
                    direct_edges[rid].append((nid, ref.release_id))
                    max_child_depth = max(max_child_depth, depths[ref.release_id])
                    child_lbl = unit_labels[ref.release_id]
                    child_map = unit_maps[ref.release_id]
                    if fnode.unit and child_lbl and fnode.unit != child_lbl:
                        raise ValueError(f"节点 {nid} 声明单位 {fnode.unit} 与子发布 {ref.release_id} 单位 {child_lbl} 不一致。")
                    if fnode.unit and child_map and len(child_map) == 1 and next(iter(child_map.values())) == 1:
                        only_u = next(iter(child_map))
                        if fnode.unit != only_u:
                            raise ValueError(f"节点 {nid} 声明单位 {fnode.unit} 与子发布量纲 {only_u} 冲突。")
                    node_labels[nid] = fnode.unit or child_lbl
                    node_maps[nid] = dict(child_map) if child_map else _unit_map(fnode.unit)
                elif fnode.op in ("add", "subtract"):
                    in_maps = [node_maps[c] for c in fnode.inputs]
                    first_map = in_maps[0]
                    if any(m != first_map for m in in_maps[1:]):
                        raise ValueError(f"跨指标公式节点 {nid} 禁止直接加减不同单位量纲（{in_maps}）。")
                    in_lbls = {node_labels[c] for c in fnode.inputs if node_labels[c]}
                    if len(in_lbls) > 1:
                        raise ValueError(f"跨指标公式节点 {nid} 禁止直接加减不同单位（{sorted(in_lbls)}）。")
                    inferred_lbl = next(iter(in_lbls), "")
                    if fnode.unit and inferred_lbl and fnode.unit != inferred_lbl:
                        raise ValueError(f"公式节点 {nid} 单位 {fnode.unit} 与推导单位 {inferred_lbl} 不一致。")
                    if fnode.unit and first_map and len(first_map) == 1 and next(iter(first_map.values())) == 1:
                        if fnode.unit != next(iter(first_map)):
                            raise ValueError(f"公式节点 {nid} 声明单位 {fnode.unit} 与输入量纲 {first_map} 冲突。")
                    node_labels[nid] = fnode.unit or inferred_lbl
                    node_maps[nid] = dict(first_map) if first_map else _unit_map(fnode.unit)
                else:
                    combined = _combine_unit_maps(fnode.op, [node_maps[c] for c in fnode.inputs])
                    if fnode.unit and combined and len(combined) == 1 and next(iter(combined.values())) == 1:
                        only_u = next(iter(combined))
                        if fnode.unit != only_u:
                            raise ValueError(
                                f"公式节点 {nid} 推导量纲为 {only_u}，禁止用显式单位 {fnode.unit} 改写量纲。"
                            )
                    node_labels[nid] = fnode.unit
                    node_maps[nid] = combined if combined else _unit_map(fnode.unit)

            depths[rid] = max_child_depth + 1 if max_child_depth >= 0 else 0
            if depths[rid] > _MAX_METRIC_DAG_DEPTH:
                raise ValueError(f"跨指标依赖图深度（{depths[rid]}）超过上限（{_MAX_METRIC_DAG_DEPTH}）。")
            derived_lbl = node_labels[g.output]
            derived_map = node_maps[g.output]
            if g.unit and derived_lbl and g.unit != derived_lbl:
                raise ValueError(f"发布 {rid} 的输出单位 {g.unit} 与跨指标推导单位 {derived_lbl} 不一致。")
            if g.unit and derived_map and len(derived_map) == 1 and next(iter(derived_map.values())) == 1:
                if g.unit != next(iter(derived_map)):
                    raise ValueError(f"发布 {rid} 的输出单位 {g.unit} 与推导量纲 {derived_map} 冲突。")
            unit_labels[rid] = g.unit or derived_lbl
            unit_maps[rid] = derived_map if derived_map else _unit_map(g.unit)

        stack = [child_rid for _, child_rid in direct_edges[parent_rid]]
        while stack:
            cur = stack.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            stack.extend(child_rid for _, child_rid in direct_edges[cur])
        if reachable != set(self.resolved_releases):
            extra = sorted(set(self.resolved_releases) - reachable)
            raise ValueError(f"resolved_releases 包含未被引用的游离发布：{extra}。")

        valid_parent_nodes = set(parent_def.operands) | set(parent_def.formulas)
        valid_primitives = (
            set(parent_def.operands)
            | {nid for nid, fn in parent_def.formulas.items() if fn.op == "metric_ref"}
            | set(self.resolved_releases)
            | {f"{rid}:{oid}" for rid, rel in self.resolved_releases.items() for oid in rel.definition.operands}
        )
        seen_gids: set[str] = set()
        seen_members: set[str] = set()
        for grp in self.linked_player_groups:
            if grp.group_id in seen_gids:
                raise ValueError(f"存在重复的联动替换组标识 {grp.group_id}。")
            seen_gids.add(grp.group_id)
            unknown_nodes = sorted(set(grp.member_nodes) - valid_parent_nodes)
            if unknown_nodes:
                raise ValueError(f"联动替换组 {grp.group_id} 包含父图中不存在的节点：{unknown_nodes}。")
            unknown_prims = sorted(set(grp.shared_primitives) - valid_primitives)
            if unknown_prims:
                raise ValueError(f"联动替换组 {grp.group_id} 包含不存在的共享原语：{unknown_prims}。")
            overlap = seen_members & set(grp.member_nodes)
            if overlap:
                raise ValueError(f"联动替换组存在重叠节点：{sorted(overlap)}。")
            seen_members.update(grp.member_nodes)

        expected_digest = _metric_dag_digest(self.parent_release, self.resolved_releases, self.topological_releases)
        if self.dependency_digest != expected_digest:
            raise ValueError("MetricDagBundle 的 dependency_digest 与父及解析子发布集合不一致。")
        return self


class CompositeExecutionResultV3(Contract):
    """Sealed multi-metric composite execution cryptographically reconciled bottom-up against its DAG."""

    dag: MetricDagBundle
    parent_result: ExecutionResultV2
    child_results: dict[Member, ExecutionResultV2] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    watermark_closure: CommonWatermarkClosure
    reused_child_aliases: dict[str, Member] = Field(default_factory=dict, max_length=_MAX_DAG_EDGES)
    hybrid_local_results: dict[Member, ExecutionResultV2] = Field(
        default_factory=dict, max_length=_MAX_METRIC_RELEASES + 1, exclude_if=lambda v: not v
    )
    replay_displays: dict[Member, DisplaySpec] = Field(
        default_factory=dict, max_length=_MAX_METRIC_RELEASES + 1, exclude_if=lambda v: not v
    )

    @model_validator(mode="after")
    def validate_composite_result(self) -> Self:
        parent_rel = self.dag.parent_release
        parent_def = parent_rel.definition
        closure = self.watermark_closure
        if closure.parent_release_id != parent_rel.release_id or closure.parent_fingerprint != parent_rel.fingerprint:
            raise ValueError("watermark_closure 的父发布坐标与 MetricDagBundle 不一致。")
        if closure.calendar != parent_def.binding.calendar:
            raise ValueError("watermark_closure 的业务日历与父发布不一致。")
        if closure.parent_has_local_facts != bool(parent_def.facts):
            raise ValueError("watermark_closure.parent_has_local_facts 必须与父发布是否包含局部事实严格一致。")

        expected_rids = set(self.dag.topological_releases)
        dep_by_rid = {d.release_id: d for d in closure.dependencies}
        if set(dep_by_rid) != expected_rids or set(self.child_results) != expected_rids:
            raise ValueError("watermark_closure、child_results 与 MetricDagBundle 的依赖子发布集合必须完全一致。")

        if self.parent_result.parent_total is None:
            raise ValueError("复合指标 parent_result 必须提供已证 parent_total。")
        parent_total_val = _safe_number(self.parent_result.parent_total, "复合指标 parent_total")

        parent_rank = _ASSURANCE_RANK[self.parent_result.assurance.achieved_level]
        closure_rank = _ASSURANCE_RANK[closure.minimum_achieved_level]
        if parent_rank > closure_rank:
            raise ValueError("复合指标的完整度等级不得高于任一依赖子指标的实际完整度。")

        pmat = self.parent_result.replay_material
        p_actor = pmat.get("actor_domain")
        p_groups = pmat.get("groups")
        p_pins = pmat.get("source_pins")
        p_side = pmat.get("side", "target")
        p_purpose = pmat.get("purpose")
        p_scope_digest = digest(pmat.get("scope_filters"))
        if not isinstance(p_actor, str) or not p_actor.strip():
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 actor_domain。")
        if not isinstance(p_groups, list) or any(type(g) is not str or not g.strip() for g in p_groups) or len(set(p_groups)) != len(p_groups):
            raise ValueError("复合指标 parent_result.replay_material 缺少有效的无重复字符串列表 groups。")
        if not isinstance(p_pins, dict) or not p_pins:
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 source_pins。")
        if type(p_side) is not str or p_side not in _VALID_SIDES:
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 side。")
        if type(p_purpose) is not str or p_purpose not in _VALID_PURPOSES:
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 purpose。")
        if pmat.get("period") != closure.period.wire():
            raise ValueError("复合指标 parent_result 的期间与 watermark_closure 不一致。")
        if pmat.get("release_id") != parent_rel.release_id or pmat.get("release_fingerprint") != parent_rel.fingerprint:
            raise ValueError("复合指标 parent_result 的发布身份与 MetricDagBundle 不一致。")
        if pmat.get("graph_fingerprint") != digest(parent_def.wire()):
            raise ValueError("复合指标 parent_result 的 graph_fingerprint 与父定义图不一致。")
        p_as_of = None if pmat.get("as_of") is None else _parse_strict_tz_datetime(pmat.get("as_of"), "parent.as_of")
        if (p_as_of is None) != (closure.as_of is None) or (
            p_as_of is not None and closure.as_of is not None and p_as_of.astimezone(UTC) != closure.as_of.astimezone(UTC)
        ):
            raise ValueError("复合指标 parent_result 的 as_of 与 watermark_closure 不一致。")

        edges_by_target: dict[str, set[str]] = {rid: set() for rid in expected_rids}
        direct_children: dict[str, set[str]] = {rid: set() for rid in [parent_rel.release_id, *expected_rids]}
        for owner_rid, owner_rel in [(parent_rel.release_id, parent_rel), *self.dag.resolved_releases.items()]:
            if owner_rel.definition.scalar_only:
                continue
            for nid, fn in owner_rel.definition.formulas.items():
                if fn.op == "metric_ref" and fn.metric_ref is not None:
                    target_rid = fn.metric_ref.release_id
                    edges_by_target[target_rid].add(f"{owner_rid}:{nid}")
                    direct_children[owner_rid].add(target_rid)

        expected_aliases = {
            ref: rid for rid, refs in edges_by_target.items() for ref in sorted(refs)[1:]
        }
        if self.reused_child_aliases != expected_aliases:
            raise ValueError(
                "reused_child_aliases 必须精确等于每个被多次引用子发布除首个规范引用外的全部复用别名集合。"
            )

        resolved_units = self.dag.resolved_units()
        boundary_utc = _calendar_cut_utc(closure.period.end, closure.calendar)
        as_of_utc = closure.as_of.astimezone(UTC) if closure.as_of is not None else None
        verified_totals: dict[str, Fraction] = {}
        verified_group_values: dict[str, dict[tuple[tuple[str, Any], ...], Fraction | None]] = {}
        verified_pins: dict[str, dict[str, str]] = {}
        verified_watermarks: dict[str, datetime | None] = {}
        expected_hybrid_rids: set[str] = set()
        fact_backed_rids: set[str] = set()
        tse_assurance = None

        def _group_sig(gmap: dict[str, Any], label: str) -> tuple[tuple[str, Any], ...]:
            sig_parts: list[tuple[str, Any]] = []
            for t in p_groups:
                v = gmap[t]
                if v is not None and type(v) not in (str, int, bool):
                    raise ValueError(f"{label} 的分组成员值类型非法（{type(v).__name__}）。")
                sig_parts.append((type(v).__name__, v))
            return tuple(sig_parts)

        def _check_typed_members(prow: dict[str, Any], label: str) -> None:
            if "members" in prow:
                mem = prow["members"]
                if (
                    not isinstance(mem, list)
                    or len(mem) != len(p_groups)
                    or any(
                        type(m) is not type(prow["groups"][t]) or m != prow["groups"][t]
                        for m, t in zip(mem, p_groups, strict=True)
                    )
                ):
                    raise ValueError(f"{label} 的分区行 members 与 groups 类型或值不一致。")

        def _op_allows_zero_aggregate(
            target_g: DefinitionGraph, oid: str, support: int | None, rule_scheds: Any = None
        ) -> bool:
            op = target_g.operands[oid]
            if op.op not in {"sum", "count", "distinct"}:
                return False
            if support == 0 or op.where is not None:
                return True
            if isinstance(rule_scheds, dict):
                f_scheds = rule_scheds.get(op.fact_id)
                if isinstance(f_scheds, dict):
                    sc = f_scheds.get(oid)
                    if isinstance(sc, dict):
                        return any(
                            isinstance(sl, dict) and sl.get("effective_predicate") is not None
                            for sl in (sc.get("slices") or [])
                        )
            return False

        def _validate_operand_val(
            target_g: DefinitionGraph,
            oid: str,
            val: Fraction,
            support: int | None,
            label: str,
            rule_scheds: Any = None,
        ) -> Fraction:
            op = target_g.operands[oid]
            if op.domain == "nonnegative" and val < 0:
                raise ValueError(f"{label} 的非负操作数 {oid} 违反适用域（{val}）。")
            if op.domain == "positive":
                if val < 0 or (val == 0 and not _op_allows_zero_aggregate(target_g, oid, support, rule_scheds)):
                    raise ValueError(f"{label} 的正值操作数 {oid} 违反适用域（{val}）。")
            return val

        def _eval_group_formula(
            target_g: DefinitionGraph,
            local_ops: dict[str, Fraction],
            local_supports: dict[str, int] | None,
            gsig: tuple[tuple[str, Any], ...],
            label: str,
            rule_scheds: Any = None,
        ) -> Fraction | None:
            row_vals: dict[str, Fraction | None] = {}
            for oid, op in target_g.operands.items():
                sup = None if local_supports is None else local_supports.get(op.fact_id)
                row_vals[oid] = _validate_operand_val(target_g, oid, local_ops[oid], sup, label, rule_scheds)
            for nid in target_g.topological_order():
                if nid in row_vals:
                    continue
                fn = target_g.formulas[nid]
                if fn.op == "metric_ref":
                    assert fn.metric_ref is not None
                    row_vals[nid] = verified_group_values[fn.metric_ref.release_id][gsig]
                elif fn.op == "constant":
                    row_vals[nid] = _safe_number(fn.constant_value, f"{label}.{nid}")
                else:
                    terms_opt = [row_vals[c] for c in fn.inputs]
                    if any(tv is None for tv in terms_opt):
                        row_vals[nid] = None
                    else:
                        terms = [tv for tv in terms_opt if tv is not None]
                        if fn.op == "add":
                            out = sum(terms, Fraction())
                        elif fn.op == "subtract":
                            out = terms[0] - terms[1]
                        elif fn.op == "multiply":
                            out = prod(terms, start=Fraction(1))
                        elif fn.op == "divide":
                            legal = terms[1] > 0 if fn.denominator == "positive" else terms[1] != 0
                            out = (terms[0] / terms[1]) if legal else None
                        else:
                            raise ValueError(f"未知公式算子 {fn.op}。")
                        row_vals[nid] = None if out is None else _safe_number(out, f"{label}.{nid}")
            return row_vals[target_g.output]

        def _parse_latest_at_key(raw: Any, label: str) -> tuple[str, Any]:
            if type(raw) is not str or not raw.strip():
                raise ValueError(f"{label} 的 latest 终态时间标记必须为非空 ISO 字符串。")
            s = raw.strip()
            if "T" in s or " " in s:
                dt_val = _parse_strict_tz_datetime(s, label).astimezone(UTC)
                p_start_utc = _calendar_cut_utc(closure.period.start, closure.calendar)
                if not (p_start_utc <= dt_val < boundary_utc):
                    raise ValueError(f"{label} 的 latest 终态时间 {s} 超出请求期间范围。")
                return ("dt", dt_val)
            try:
                d_val = date.fromisoformat(s)
            except ValueError as exc:
                raise ValueError(f"{label} 的 latest 终态日期格式非法：{exc}") from None
            if not (closure.period.start <= d_val < closure.period.end):
                raise ValueError(f"{label} 的 latest 终态日期 {s} 超出请求期间 [{closure.period.start}, {closure.period.end})。")
            return ("date", d_val)

        def _distinct_group_key(val: Any, value_kind: str, label: str) -> tuple[str, Any]:
            if val is None:
                if value_kind == "number":
                    return ("number", "0")
                if value_kind == "boolean":
                    return ("boolean", False)
                return ("null_zero", 0)
            if value_kind == "number":
                return ("number", exact(_safe_number(val, label)))
            if value_kind == "boolean":
                if type(val) is bool:
                    return ("boolean", val)
                if type(val) is int and val in (0, 1):
                    return ("boolean", bool(val))
                if isinstance(val, str) and val.strip().casefold() in {"true", "false", "1", "0"}:
                    return ("boolean", val.strip().casefold() in {"true", "1"})
                raise ValueError(f"{label} 的布尔分组成员值非法（{val!r}）。")
            return (type(val).__name__, val)

        def _operand_filter_sig(target_g: DefinitionGraph, oid: str, rule_scheds: Any) -> tuple[str, str, tuple[tuple[str, str, str], ...]]:
            op = target_g.operands[oid]
            w_sig = digest(op.where.wire()) if op.where is not None else ""
            active_wins: list[tuple[str, str, str]] = []
            if isinstance(rule_scheds, dict):
                f_sc = rule_scheds.get(op.fact_id)
                if isinstance(f_sc, dict) and isinstance(f_sc.get(oid), dict):
                    for sl in f_sc[oid].get("slices") or ():
                        if not isinstance(sl, dict):
                            continue
                        pred = sl.get("effective_predicate")
                        if pred is None:
                            continue
                        span = sl.get("period")
                        if not isinstance(span, dict):
                            continue
                        p_sig = digest(pred)
                        s_start, s_end = str(span.get("start", "")), str(span.get("end", ""))
                        if active_wins and active_wins[-1][1] == s_start and active_wins[-1][2] == p_sig:
                            active_wins[-1] = (active_wins[-1][0], s_end, p_sig)
                        else:
                            active_wins.append((s_start, s_end, p_sig))
            return (op.fact_id, w_sig, tuple(active_wins))

        def _operand_is_unfiltered(target_g: DefinitionGraph, oid: str, rule_scheds: Any) -> bool:
            op = target_g.operands[oid]
            if op.where is not None:
                return False
            if isinstance(rule_scheds, dict):
                f_sc = rule_scheds.get(op.fact_id)
                if isinstance(f_sc, dict) and isinstance(f_sc.get(oid), dict):
                    if any(
                        isinstance(sl, dict) and sl.get("effective_predicate") is not None
                        for sl in (f_sc[oid].get("slices") or [])
                    ):
                        return False
            return True

        def _verify_cross_operand_states(
            target_g: DefinitionGraph,
            cell_vals: dict[str, Fraction],
            cell_sup: dict[str, int] | None,
            cell_q: dict[str, int],
            cell_v: dict[str, int],
            rule_scheds: Any,
            label: str,
        ) -> None:
            # 1. Derive implied qualified/valid counts from COUNT operands and unfiltered support.
            eff_q: dict[tuple[str, str, str], int] = {}
            eff_v: dict[tuple[str, str, str, str], int] = {}
            for oid, op in target_g.operands.items():
                fsig = _operand_filter_sig(target_g, oid, rule_scheds)
                msig = (*fsig, op.measure_term or "")
                sup = cell_sup.get(op.fact_id) if isinstance(cell_sup, dict) else None
                val = cell_vals[oid]
                q_cands: list[int] = []
                v_cands: list[int] = []
                if oid in cell_q:
                    q_cands.append(cell_q[oid])
                if oid in cell_v:
                    v_cands.append(cell_v[oid])
                if _operand_is_unfiltered(target_g, oid, rule_scheds) and type(sup) is int:
                    q_cands.append(sup)
                if op.op == "count":
                    if val.denominator != 1 or val < 0:
                        raise ValueError(f"{label} 操作数 {oid}（count）值必须为非负整数。")
                    ival = int(val)
                    if not op.measure_term or op.missing in {"zero", "reject"}:
                        q_cands.append(ival)
                    if op.measure_term and op.missing in {"skip", "reject"}:
                        v_cands.append(ival)
                if op.missing == "reject":
                    if q_cands and v_cands and q_cands[0] != v_cands[0]:
                        raise ValueError(f"{label} 操作数 {oid}（missing=reject）的 qualified 与 valid 必须一致。")
                    merged = q_cands or v_cands
                    if merged:
                        q_cands.extend(merged)
                        v_cands.extend(merged)
                if q_cands:
                    if len(set(q_cands)) > 1:
                        raise ValueError(f"{label} 操作数 {oid} 的 qualified 计数与支持数或 COUNT 冲突。")
                    q0 = q_cands[0]
                    if fsig in eff_q and eff_q[fsig] != q0:
                        raise ValueError(f"{label} 同过滤条件操作数 {oid} 的 qualified 计数与其他操作数冲突。")
                    eff_q[fsig] = q0
                if v_cands and op.measure_term:
                    if len(set(v_cands)) > 1:
                        raise ValueError(f"{label} 操作数 {oid} 的 valid 计数与 COUNT 或缺失策略冲突。")
                    v0 = v_cands[0]
                    if msig in eff_v and eff_v[msig] != v0:
                        raise ValueError(f"{label} 同过滤同度量操作数 {oid} 的 valid 计数与其他操作数冲突。")
                    eff_v[msig] = v0

            # 2. Cross-check every operand against derived qualified/valid, SUM/AVG identity, and MIN/MAX bounds.
            by_measure: dict[tuple[str, str, str, str], list[str]] = {}
            for oid, op in target_g.operands.items():
                fsig = _operand_filter_sig(target_g, oid, rule_scheds)
                msig = (*fsig, op.measure_term or "")
                if op.measure_term:
                    by_measure.setdefault(msig, []).append(oid)
                q_val = eff_q.get(fsig)
                v_val = eff_v.get(msig) if op.measure_term else q_val
                if q_val is not None and v_val is not None and v_val > q_val:
                    raise ValueError(f"{label} 操作数 {oid} 的 valid（{v_val}）超过 qualified（{q_val}）。")
                if oid in cell_q and q_val is not None and cell_q[oid] != q_val:
                    raise ValueError(f"{label} 操作数 {oid} 的 reduction_states.qualified 与同条件计数不一致。")
                if oid in cell_v and v_val is not None and cell_v[oid] != v_val:
                    raise ValueError(f"{label} 操作数 {oid} 的 reduction_states.valid 与同条件计数不一致。")
                if op.op == "distinct":
                    d_lim = v_val if op.missing == "skip" else q_val
                    if d_lim is not None and cell_vals[oid] > d_lim:
                        raise ValueError(f"{label} 操作数 {oid}（distinct）基数超过有效计入行数 {d_lim}。")

            for msig, oids in by_measure.items():
                fsig = msig[:3]
                q_val = eff_q.get(fsig)
                v_val = eff_v.get(msig)
                sums = [oid for oid in oids if target_g.operands[oid].op == "sum"]
                avgs = [oid for oid in oids if target_g.operands[oid].op == "avg"]
                mins = [oid for oid in oids if target_g.operands[oid].op == "min"]
                maxs = [oid for oid in oids if target_g.operands[oid].op == "max"]
                lats = [oid for oid in oids if target_g.operands[oid].op == "latest"]
                if len(sums) > 1:
                    s0 = cell_vals[sums[0]]
                    if any(exact(cell_vals[s]) != exact(s0) for s in sums[1:]):
                        raise ValueError(f"{label} 同过滤同度量 SUM 操作数结果冲突。")
                for a_oid in avgs:
                    a_op = target_g.operands[a_oid]
                    a_denom = (
                        cell_v.get(a_oid, v_val) if a_op.missing == "skip" else cell_q.get(a_oid, q_val)
                    )
                    if sums and a_denom is not None:
                        if a_denom <= 0:
                            raise ValueError(f"{label} 操作数 {a_oid}（avg）有效分母必须为正。")
                        if exact(_safe_number(cell_vals[a_oid] * a_denom, f"{label}.{a_oid}.sum")) != exact(cell_vals[sums[0]]):
                            raise ValueError(f"{label} 操作数 {a_oid}（avg × 有效计数）与同条件 SUM 不一致。")
                for lo_oid in mins:
                    lo_op = target_g.operands[lo_oid]
                    for hi_oid in maxs:
                        hi_op = target_g.operands[hi_oid]
                        if lo_op.missing == hi_op.missing and cell_vals[lo_oid] > cell_vals[hi_oid]:
                            raise ValueError(f"{label} 同条件 MIN（{lo_oid}）大于 MAX（{hi_oid}）。")
                    for mid_oid in (*avgs, *lats):
                        mid_op = target_g.operands[mid_oid]
                        if lo_op.missing == mid_op.missing and cell_vals[mid_oid] < cell_vals[lo_oid]:
                            raise ValueError(f"{label} 同条件 {mid_oid} 小于 MIN（{lo_oid}）。")
                for hi_oid in maxs:
                    hi_op = target_g.operands[hi_oid]
                    for mid_oid in (*avgs, *lats):
                        mid_op = target_g.operands[mid_oid]
                        if hi_op.missing == mid_op.missing and cell_vals[mid_oid] > cell_vals[hi_oid]:
                            raise ValueError(f"{label} 同条件 {mid_oid} 大于 MAX（{hi_oid}）。")

        def _verify_grouped_operand_reconciliation(
            target_g: DefinitionGraph, target_res: ExecutionResultV2, label: str
        ) -> None:
            tmat = target_res.replay_material
            if "parent_digest" in tmat:
                expected_pd = digest(
                    [target_res.parent_total, target_res.parent_operands, target_res.displayed_rows, target_res.hidden_net]
                )
                if tmat["parent_digest"] != expected_pd:
                    raise ValueError(f"{label} 的 parent_digest 与父值或展示输出摘要不一致。")
            red_states = tmat.get("reduction_states")
            if red_states is not None:
                if not isinstance(red_states, dict) or not set(red_states) <= set(target_g.operands):
                    raise ValueError(f"{label} 的 reduction_states 格式或操作数键集非法。")
            rule_scheds = tmat.get("rule_schedules") if isinstance(tmat.get("rule_schedules"), dict) else None
            parent_sup_map = tmat.get("parent_support") if isinstance(tmat.get("parent_support"), dict) else None
            parent_vals = {
                oid: _safe_number(target_res.parent_operands[oid], f"{label}.{oid}")
                for oid in sorted(target_g.operands)
            }
            if not p_groups:
                p_q_map: dict[str, int] = {}
                p_v_map: dict[str, int] = {}
                if isinstance(red_states, dict):
                    for oid, st in red_states.items():
                        op = target_g.operands[oid]
                        if not isinstance(st, dict) or not isinstance(st.get("parent"), dict) or st.get("groups", []) != []:
                            raise ValueError(f"{label} 未分组时操作数 {oid} 的 reduction_states 格式非法。")
                        pq, pv = st["parent"].get("qualified"), st["parent"].get("valid")
                        if type(pq) is not int or type(pv) is not int or not (0 <= pv <= pq):
                            raise ValueError(f"{label} 操作数 {oid} 的父级 reduction_states 计入数非法。")
                        psup = parent_sup_map.get(op.fact_id) if parent_sup_map is not None else None
                        if type(psup) is int and pq > psup:
                            raise ValueError(f"{label} 操作数 {oid} 的父级 qualified 大于 parent_support。")
                        if op.op == "latest":
                            _parse_latest_at_key(st["parent"].get("at"), f"{label}.{oid}.parent.at")
                        p_q_map[oid] = pq
                        p_v_map[oid] = pv
                _verify_cross_operand_states(target_g, parent_vals, parent_sup_map, p_q_map, p_v_map, rule_scheds, label)
                return
            parts = target_res.full_partitions
            if not parts:
                for oid, op in target_g.operands.items():
                    pv = parent_vals[oid]
                    if op.op in {"sum", "count", "distinct"}:
                        if pv != 0:
                            raise ValueError(f"{label} 分区为空但 {oid} 父操作数非零（{pv}）。")
                    else:
                        raise ValueError(f"{label} 分区为空，聚合操作数 {oid}（{op.op}）不可能存在已证父值。")
                return
            parent_q_map: dict[str, int] = {}
            parent_v_map: dict[str, int] = {}
            group_q_maps: list[dict[str, int]] = [{} for _ in parts]
            group_v_maps: list[dict[str, int]] = [{} for _ in parts]
            group_val_maps: list[dict[str, Fraction]] = [
                {
                    oid_k: _safe_number(row["operands"][oid_k], f"{label}.part.{oid_k}")
                    for oid_k in sorted(target_g.operands)
                }
                for row in parts
            ]
            # Precompute exact per-filter qualified counts, exact same-measure valid counts, and per-group lower bounds
            # from ALL sibling operands (COUNT, DISTINCT, SUM+AVG, MIN/MAX/LATEST, reduction_states).
            exact_q_by_fsig: dict[tuple[str, str, tuple[tuple[str, str, str], ...]], tuple[int, list[int]]] = {}
            exact_pq_by_fsig: dict[tuple[str, str, tuple[tuple[str, str, str], ...]], int] = {}
            exact_part_q_by_fsig: dict[tuple[str, str, tuple[tuple[str, str, str], ...]], list[int | None]] = {}
            exact_gv_by_msig: dict[tuple[str, str, tuple[tuple[str, str, str], ...], str], tuple[int | None, list[int | None]]] = {}
            valid_lb_by_fsig: dict[tuple[str, str, tuple[tuple[str, str, str], ...]], list[int]] = {}
            parent_lb_by_fsig: dict[tuple[str, str, tuple[tuple[str, str, str], ...]], int] = {}

            def _record_part_q(fsig_key: Any, g_qs_in: list[int | None]) -> None:
                cur = exact_part_q_by_fsig.get(fsig_key, [None] * len(parts))
                new_g = list(cur)
                for i_g, gq_in in enumerate(g_qs_in):
                    if gq_in is not None:
                        if new_g[i_g] is not None and new_g[i_g] != gq_in:
                            raise ValueError(f"{label} 分组[{i_g}] 同过滤条件精确计入数冲突。")
                        new_g[i_g] = gq_in
                exact_part_q_by_fsig[fsig_key] = new_g

            def _record_lb(fsig_key: Any, p_lb: int | None, g_lbs: list[int | None] | None) -> None:
                if p_lb is not None:
                    parent_lb_by_fsig[fsig_key] = max(parent_lb_by_fsig.get(fsig_key, 0), p_lb)
                if g_lbs is not None:
                    cur = valid_lb_by_fsig.get(fsig_key)
                    if cur is None:
                        valid_lb_by_fsig[fsig_key] = [x or 0 for x in g_lbs]
                    else:
                        valid_lb_by_fsig[fsig_key] = [max(a, b or 0) for a, b in zip(cur, g_lbs, strict=True)]

            def _record_exact_v(msig_key: Any, p_v: int | None, g_vs_in: list[int | None] | None) -> None:
                cur_p, cur_g = exact_gv_by_msig.get(msig_key, (None, [None] * len(parts)))
                if p_v is not None:
                    if cur_p is not None and cur_p != p_v:
                        raise ValueError(f"{label} 同过滤同度量有效计数冲突（{cur_p} vs {p_v}）。")
                    cur_p = p_v
                if g_vs_in is not None:
                    new_g = list(cur_g)
                    for i_g, gv_in in enumerate(g_vs_in):
                        if gv_in is not None:
                            if new_g[i_g] is not None and new_g[i_g] != gv_in:
                                raise ValueError(f"{label} 分组[{i_g}] 同过滤同度量有效计数冲突。")
                            new_g[i_g] = gv_in
                    cur_g = new_g
                exact_gv_by_msig[msig_key] = (cur_p, cur_g)

            sum_by_msig: dict[tuple[str, str, tuple[tuple[str, str, str], ...], str], tuple[Fraction, list[Fraction]]] = {}
            for oid_k, op_k in target_g.operands.items():
                fsig_k = _operand_filter_sig(target_g, oid_k, rule_scheds)
                msig_k = (*fsig_k, op_k.measure_term or "")
                pv_k = parent_vals[oid_k]
                gvs_k = [group_val_maps[i][oid_k] for i in range(len(parts))]
                if op_k.op == "sum" and op_k.measure_term:
                    sum_by_msig.setdefault(msig_k, (pv_k, gvs_k))
                elif op_k.op == "count":
                    if pv_k.denominator == 1 and pv_k >= 0 and all(gv.denominator == 1 and gv >= 0 for gv in gvs_k):
                        p_int, g_ints = int(pv_k), [int(gv) for gv in gvs_k]
                        if not op_k.measure_term or op_k.missing in {"zero", "reject"}:
                            exact_q_by_fsig.setdefault(fsig_k, (p_int, g_ints))
                            exact_pq_by_fsig.setdefault(fsig_k, p_int)
                        if op_k.measure_term and op_k.missing in {"skip", "reject"}:
                            _record_exact_v(msig_k, p_int, g_ints)
                        _record_lb(fsig_k, p_int, g_ints)
                elif op_k.op == "distinct":
                    if pv_k.denominator == 1 and pv_k >= 0 and all(gv.denominator == 1 and gv >= 0 for gv in gvs_k):
                        _record_lb(fsig_k, int(pv_k), [int(gv) for gv in gvs_k])
                elif op_k.op in {"min", "max", "avg", "latest"}:
                    _record_lb(fsig_k, 1, [1] * len(parts))
                if isinstance(red_states, dict) and isinstance(red_states.get(oid_k), dict):
                    st_k = red_states[oid_k]
                    pst_k, gsts_k = st_k.get("parent"), st_k.get("groups")
                    if (
                        isinstance(pst_k, dict)
                        and type(pst_k.get("qualified")) is int
                        and isinstance(gsts_k, list)
                        and len(gsts_k) == len(parts)
                        and all(isinstance(gs, dict) and type(gs.get("qualified")) is int for gs in gsts_k)
                    ):
                        gq_ints = [gs["qualified"] for gs in gsts_k]
                        exact_q_by_fsig.setdefault(fsig_k, (pst_k["qualified"], gq_ints))
                        exact_pq_by_fsig.setdefault(fsig_k, pst_k["qualified"])
                        _record_lb(fsig_k, pst_k["qualified"], gq_ints)
                        if type(pst_k.get("valid")) is int and all(type(gs.get("valid")) is int for gs in gsts_k):
                            gv_ints = [gs["valid"] for gs in gsts_k]
                            if op_k.measure_term:
                                _record_exact_v(msig_k, pst_k["valid"], gv_ints)
                            _record_lb(fsig_k, pst_k["valid"], gv_ints)

            # Cross-check identical (fsig, measure_term, missing) DISTINCT equality, same-term skip/zero DISTINCT
            # reconciliation, and unequal extrema raising per-cell row floor to 2!
            dist_by_msig_miss: dict[tuple[Any, str], tuple[Fraction, list[Fraction]]] = {}
            dist_skip_by_msig: dict[Any, tuple[Fraction, list[Fraction]]] = {}
            dist_zero_by_msig: dict[Any, tuple[Fraction, list[Fraction]]] = {}
            extrema_by_msig_miss: dict[tuple[Any, str], list[tuple[Fraction, list[Fraction]]]] = {}
            for oid_k, op_k in target_g.operands.items():
                fsig_k = _operand_filter_sig(target_g, oid_k, rule_scheds)
                msig_k = (*fsig_k, op_k.measure_term or "")
                pv_k = parent_vals[oid_k]
                gvs_k = [group_val_maps[i][oid_k] for i in range(len(parts))]
                if op_k.op == "distinct" and op_k.measure_term:
                    dkey = (msig_k, op_k.missing)
                    if dkey in dist_by_msig_miss:
                        prev_p, prev_g = dist_by_msig_miss[dkey]
                        if exact(prev_p) != exact(pv_k) or any(
                            exact(a) != exact(b) for a, b in zip(prev_g, gvs_k, strict=True)
                        ):
                            raise ValueError(f"{label} 同过滤同度量同缺失策略的 DISTINCT 操作数 {oid_k} 结果不一致。")
                    else:
                        dist_by_msig_miss[dkey] = (pv_k, gvs_k)
                    if op_k.missing == "skip":
                        dist_skip_by_msig[msig_k] = (pv_k, gvs_k)
                    elif op_k.missing == "zero":
                        dist_zero_by_msig[msig_k] = (pv_k, gvs_k)
                elif op_k.op in {"min", "max", "avg", "latest"} and op_k.measure_term:
                    extrema_by_msig_miss.setdefault((msig_k, op_k.missing), []).append((pv_k, gvs_k))
            for msig_k, (zp, zg) in dist_zero_by_msig.items():
                if msig_k in dist_skip_by_msig:
                    sp, sg = dist_skip_by_msig[msig_k]
                    if not (Fraction(0) <= zp - sp <= Fraction(1)):
                        raise ValueError(f"{label} 同过滤同度量 DISTINCT(zero) 与 DISTINCT(skip) 父基数差超出 [0, 1]。")
                    for idx_d, (zv, sv) in enumerate(zip(zg, sg, strict=True)):
                        if not (Fraction(0) <= zv - sv <= Fraction(1)):
                            raise ValueError(f"{label} 分组[{idx_d}] 同过滤同度量 DISTINCT(zero) 与 DISTINCT(skip) 基数差超出 [0, 1]。")
            for (msig_k, _miss_k), ext_list in extrema_by_msig_miss.items():
                if len(ext_list) < 2:
                    continue
                fsig_k = msig_k[:3]
                p_vals_e = {exact(pv_e) for pv_e, _ in ext_list}
                g_lbs_e = [
                    2 if len({exact(gvs_e[i]) for _, gvs_e in ext_list}) >= 2 else 1
                    for i in range(len(parts))
                ]
                _record_lb(fsig_k, 2 if len(p_vals_e) >= 2 else 1, g_lbs_e)

            # Derive exact denominators from sibling SUM + AVG pairs on the same (fsig, measure_term).
            for oid_k, op_k in target_g.operands.items():
                if op_k.op != "avg" or not op_k.measure_term:
                    continue
                fsig_k = _operand_filter_sig(target_g, oid_k, rule_scheds)
                msig_k = (*fsig_k, op_k.measure_term)
                if msig_k not in sum_by_msig:
                    continue
                p_sum, g_sums = sum_by_msig[msig_k]
                p_avg = parent_vals[oid_k]
                g_avgs = [group_val_maps[i][oid_k] for i in range(len(parts))]
                p_den: int | None = None
                if p_avg != 0:
                    ratio_p = p_sum / p_avg
                    if ratio_p.denominator != 1 or ratio_p <= 0:
                        raise ValueError(f"{label} 同条件 SUM/AVG（{oid_k}）推导父级有效计数非正整数。")
                    p_den = int(ratio_p)
                g_dens: list[int | None] = []
                for idx_d, (gs_v, ga_v) in enumerate(zip(g_sums, g_avgs, strict=True)):
                    if ga_v != 0:
                        ratio_g = gs_v / ga_v
                        if ratio_g.denominator != 1 or ratio_g <= 0:
                            raise ValueError(f"{label} 分组[{idx_d}] 同条件 SUM/AVG（{oid_k}）推导有效计数非正整数。")
                        g_dens.append(int(ratio_g))
                    else:
                        g_dens.append(None)
                if p_den is not None and g_dens.count(None) == 1:
                    miss_i = g_dens.index(None)
                    rem = p_den - sum(x for x in g_dens if x is not None)
                    if rem <= 0:
                        raise ValueError(f"{label} 同条件 SUM/AVG（{oid_k}）分组计数之和超出父级计数。")
                    g_dens[miss_i] = rem
                if p_den is None and all(x is not None for x in g_dens):
                    p_den = sum(int(x) for x in g_dens if x is not None)
                if op_k.missing in {"zero", "reject"}:
                    if p_den is not None:
                        if fsig_k in exact_pq_by_fsig and exact_pq_by_fsig[fsig_k] != p_den:
                            raise ValueError(f"{label} 同条件 SUM/AVG（{oid_k}）推导父级计入数与兄弟计数冲突。")
                        exact_pq_by_fsig[fsig_k] = p_den
                    _record_part_q(fsig_k, g_dens)
                    if p_den is not None and all(x is not None for x in g_dens):
                        exact_q_by_fsig.setdefault(fsig_k, (p_den, [int(x) for x in g_dens if x is not None]))
                if op_k.missing in {"skip", "reject"}:
                    _record_exact_v(msig_k, p_den, g_dens)
                _record_lb(fsig_k, p_den, g_dens)
            # Reserved "__unknown__" cannot appear on any group term directly bound on a positive-support fact.
            for idx, row in enumerate(parts):
                row_groups = row.get("groups") if isinstance(row.get("groups"), dict) else {}
                row_sup = row.get("support") if isinstance(row.get("support"), dict) else {}
                for gt in p_groups:
                    if row_groups.get(gt) == "__unknown__":
                        for fid, fb in target_g.binding.facts.items():
                            f_sup = row_sup.get(fid)
                            if gt in fb.term_columns and (f_sup is None or (type(f_sup) is int and f_sup > 0)):
                                raise ValueError(
                                    f"{label} 分区[{idx}] 直连事实 {fid} 的分组键 {gt} 存在保留缺失标记 '__unknown__'。"
                                )
            for oid, op in target_g.operands.items():
                parent_val = parent_vals[oid]
                part_vals = [group_val_maps[idx][oid] for idx in range(len(parts))]
                part_sups = [
                    row["support"].get(op.fact_id) if isinstance(row.get("support"), dict) else None
                    for row in parts
                ]
                parent_sup = parent_sup_map.get(op.fact_id) if parent_sup_map is not None else None
                st = red_states.get(oid) if isinstance(red_states, dict) else None
                p_q = p_v = None
                g_qs: list[int] | None = None
                g_vs: list[int] | None = None
                p_st = None
                g_sts = None
                if st is not None:
                    if not isinstance(st, dict):
                        raise ValueError(f"{label} 操作数 {oid} 的 reduction_states 条目必须为字典。")
                    p_st = st.get("parent")
                    g_sts = st.get("groups")
                    if not isinstance(p_st, dict) or not isinstance(g_sts, list) or len(g_sts) != len(parts):
                        raise ValueError(f"{label} 操作数 {oid} 的 reduction_states 父/分组状态数量与分区不一致。")
                    p_q, p_v = p_st.get("qualified"), p_st.get("valid")
                    if type(p_q) is not int or type(p_v) is not int or not (0 <= p_v <= p_q):
                        raise ValueError(f"{label} 操作数 {oid} 的父级 reduction_states 计入数非法。")
                    if type(parent_sup) is int and p_q > parent_sup:
                        raise ValueError(f"{label} 操作数 {oid} 的父级 qualified 大于 parent_support。")
                    g_qs, g_vs = [], []
                    for idx, (gs, gsup) in enumerate(zip(g_sts, part_sups, strict=True)):
                        if not isinstance(gs, dict):
                            raise ValueError(f"{label} 操作数 {oid} 的分组 reduction_states[{idx}] 必须为字典。")
                        gq, gv = gs.get("qualified"), gs.get("valid")
                        if type(gq) is not int or type(gv) is not int or not (0 <= gv <= gq):
                            raise ValueError(f"{label} 操作数 {oid} 的分组 reduction_states[{idx}] 计入数非法。")
                        if type(gsup) is int and gq > gsup:
                            raise ValueError(f"{label} 操作数 {oid} 的分组 qualified 大于分区 support。")
                        g_qs.append(gq)
                        g_vs.append(gv)
                        group_q_maps[idx][oid] = gq
                        group_v_maps[idx][oid] = gv
                    if sum(g_qs) != p_q or sum(g_vs) != p_v:
                        raise ValueError(f"{label} 操作数 {oid} 的分组 reduction_states 计入数与父级不守恒。")
                    parent_q_map[oid] = p_q
                    parent_v_map[oid] = p_v
                if op.op in {"sum", "count"}:
                    p_sum = sum(part_vals, Fraction())
                    if exact(_safe_number(p_sum, f"{label}.part_sum.{oid}")) != exact(parent_val):
                        raise ValueError(f"{label} 的分组 {oid} 汇总与父操作数不守恒。")
                elif op.op == "min":
                    if exact(min(part_vals)) != exact(parent_val):
                        raise ValueError(f"{label} 的分组 {oid}（min）与父操作数不一致。")
                elif op.op == "max":
                    if exact(max(part_vals)) != exact(parent_val):
                        raise ValueError(f"{label} 的分组 {oid}（max）与父操作数不一致。")
                elif op.op == "avg":
                    if not (min(part_vals) <= parent_val <= max(part_vals)):
                        raise ValueError(f"{label} 的分组 {oid}（avg）父操作数超出分组值域范围。")
                    if p_q is not None and p_v is not None and g_qs is not None and g_vs is not None:
                        p_denom = p_v if op.missing == "skip" else p_q
                        g_denoms = [gv if op.missing == "skip" else gq for gq, gv in zip(g_qs, g_vs, strict=True)]
                        if p_denom <= 0 or any(gd <= 0 for gd in g_denoms):
                            raise ValueError(f"{label} 的分组 {oid}（avg）reduction_states 有效分母必须为正。")
                        weighted_sum = sum((pv * gd for pv, gd in zip(part_vals, g_denoms, strict=True)), Fraction())
                        if exact(_safe_number(weighted_sum, f"{label}.avg_sum.{oid}")) != exact(
                            _safe_number(parent_val * p_denom, f"{label}.avg_parent.{oid}")
                        ):
                            raise ValueError(f"{label} 的分组 {oid}（avg）加权汇总与父操作数不守恒。")
                elif op.op == "latest":
                    if not any(exact(pv) == exact(parent_val) for pv in part_vals):
                        raise ValueError(f"{label} 的分组 {oid}（latest）父操作数不属于任何分组成员值。")
                    day_t = target_g.facts[op.fact_id].day_term
                    day_grouped = day_t in p_groups
                    g_group_days: list[date] = []
                    if day_grouped:
                        for idx, row in enumerate(parts):
                            raw_d = row["groups"][day_t] if isinstance(row.get("groups"), dict) else None
                            if type(raw_d) is not str:
                                raise ValueError(f"{label} 分区行[{idx}] 业务日键 {day_t} 必须为 ISO 日期字符串。")
                            try:
                                d_parsed = date.fromisoformat(raw_d)
                            except ValueError as exc:
                                raise ValueError(f"{label} 分区行[{idx}] 业务日键 {day_t} 格式非法：{exc}") from None
                            g_group_days.append(d_parsed)
                        max_g_day = max(g_group_days)
                        if any(
                            exact(pv) != exact(parent_val)
                            for pv, gd in zip(part_vals, g_group_days, strict=True)
                            if gd == max_g_day
                        ):
                            raise ValueError(f"{label} 按业务日分组的 {oid}（latest）最新业务日存在与父级不一致的值。")
                    if p_st is not None and g_sts is not None:
                        p_at = _parse_latest_at_key(p_st.get("at"), f"{label}.{oid}.parent.at")
                        g_ats = [_parse_latest_at_key(gs.get("at"), f"{label}.{oid}.group[{i}].at") for i, gs in enumerate(g_sts)]
                        if any(ga[0] != p_at[0] for ga in g_ats):
                            raise ValueError(f"{label} 的分组 {oid}（latest）终态时间类型与父级不一致。")
                        if day_grouped:
                            for idx, (ga, gd) in enumerate(zip(g_ats, g_group_days, strict=True)):
                                if ga[0] != "date" or ga[1] != gd:
                                    raise ValueError(f"{label} 按业务日分组的 {oid}（latest）分组[{idx}] 终态日期与分组键不一致。")
                        max_at = max(ga[1] for ga in g_ats)
                        if p_at[1] != max_at:
                            raise ValueError(f"{label} 的分组 {oid}（latest）父级终态时间与分组最大时间不一致。")
                        if any(exact(pv) != exact(parent_val) for pv, ga in zip(part_vals, g_ats, strict=True) if ga[1] == max_at):
                            raise ValueError(f"{label} 的分组 {oid}（latest）最新时点存在与父级不一致的分组值。")
                elif op.op == "distinct":
                    if parent_val.denominator != 1 or parent_val < 0 or any(pv.denominator != 1 or pv < 0 for pv in part_vals):
                        raise ValueError(f"{label} 的分组 {oid}（distinct）基数必须为非负整数。")
                    part_total = sum(part_vals, Fraction())
                    if not (max(part_vals) <= parent_val <= part_total):
                        raise ValueError(f"{label} 的分组 {oid}（distinct）父基数超出分组上下界 [max, sum]。")
                    if type(parent_sup) is int and parent_val > parent_sup:
                        raise ValueError(f"{label} 的分组 {oid}（distinct）父基数大于 parent_support。")
                    if sum(1 for pv in part_vals if pv > 0) <= 1 and exact(parent_val) != exact(part_total):
                        raise ValueError(f"{label} 的单非空分组 {oid}（distinct）父基数必须等于该分组基数。")
                    if p_q is not None and p_v is not None and g_qs is not None and g_vs is not None:
                        p_denom = p_v if op.missing == "skip" else p_q
                        g_denoms = [gv if op.missing == "skip" else gq for gq, gv in zip(g_qs, g_vs, strict=True)]
                        if parent_val > p_denom or any(pv > gd for pv, gd in zip(part_vals, g_denoms, strict=True)):
                            raise ValueError(f"{label} 的分组 {oid}（distinct）基数超过有效计入行数。")
                    if op.measure_term and op.measure_term in p_groups:
                        m_kind = target_g.glossary.terms[op.measure_term].value_kind
                        is_lookup_term = op.measure_term not in target_g.binding.facts[op.fact_id].term_columns
                        unknown_member_edges = (
                            {
                                e.edge_id
                                for e in target_g.binding.relations.values()
                                if e.from_fact == op.fact_id
                                and op.measure_term in e.exposed_terms
                                and e.unmatched_policy == "unknown_member"
                            }
                            if is_lookup_term and m_kind in {"text", "identity", "code"}
                            else set()
                        )
                        supplied_unknown_literal = bool(unknown_member_edges)
                        fp_fact = target_res.assurance.fact_proofs.get(op.fact_id)
                        jp_list = fp_fact.join_proofs if fp_fact is not None else []
                        edge_jps = [jp for jp in jp_list if jp.edge_id in unknown_member_edges]
                        active_keys: set[tuple[str, Any]] = set()
                        unknown_indices: list[int] = []
                        for idx, (row, pv) in enumerate(zip(parts, part_vals, strict=True)):
                            raw_gval = row["groups"][op.measure_term] if isinstance(row.get("groups"), dict) else None
                            if supplied_unknown_literal and raw_gval == "__unknown__":
                                unknown_indices.append(idx)
                                continue
                            if pv not in (Fraction(0), Fraction(1)):
                                raise ValueError(f"{label} 按度量键 {op.measure_term} 分组的 distinct 分组[{idx}] 基数只能为 0 或 1。")
                            gval = None if (is_lookup_term and raw_gval == "__unknown__") else raw_gval
                            if g_qs is not None and g_vs is not None:
                                if gval is None and g_vs[idx] != 0:
                                    raise ValueError(
                                        f"{label} 按度量键 {op.measure_term} 分组的缺失分组[{idx}] valid 计数必须为 0。"
                                    )
                                if gval is not None and g_vs[idx] != g_qs[idx]:
                                    raise ValueError(
                                        f"{label} 按度量键 {op.measure_term} 分组的非空分组[{idx}] valid 计数必须等于 qualified。"
                                    )
                                g_denom = g_vs[idx] if op.missing == "skip" else g_qs[idx]
                                if (g_denom > 0 and pv != 1) or (g_denom == 0 and pv != 0):
                                    raise ValueError(f"{label} 按度量键 {op.measure_term} 分组的 distinct 分组[{idx}] 基数与有效行数冲突。")
                            row_f_sup = part_sups[idx]
                            norm_key = (
                                _distinct_group_key(gval, m_kind, f"{label}.part[{idx}].{op.measure_term}")
                                if (pv == 1 or row_f_sup is None or (type(row_f_sup) is int and row_f_sup > 0))
                                else None
                            )
                            if pv == 1:
                                if gval is None and op.missing == "skip":
                                    raise ValueError(f"{label} 按度量键 {op.measure_term} 分组的 distinct(skip) 空值分组不得计入基数 1。")
                                assert norm_key is not None
                                active_keys.add(norm_key)

                        if supplied_unknown_literal:
                            if g_qs is not None and g_vs is not None and p_q is not None:
                                total_l = 0
                                for idx in unknown_indices:
                                    gq_i, gv_i = g_qs[idx], g_vs[idx]
                                    total_l += gv_i
                                    has_null_rows = gv_i < gq_i
                                    has_lit_rows = gv_i > 0
                                    expected_pv = int(has_lit_rows) + (int(has_null_rows) if op.missing == "zero" else 0)
                                    if int(part_vals[idx]) != expected_pv:
                                        raise ValueError(
                                            f"{label} 按度量键 {op.measure_term} 分组的 '__unknown__' 分组[{idx}] 基数"
                                            f"（{int(part_vals[idx])}）与有效行数冲突。"
                                        )
                                    if has_lit_rows:
                                        active_keys.add(("str", "__unknown__"))
                                    if has_null_rows and op.missing == "zero":
                                        active_keys.add(("null_zero", 0))
                                for jp in edge_jps:
                                    n_in, u_unm = jp.input_fact_rows, jp.unmatched_rows
                                    lo_l = max(0, p_q - (n_in - u_unm))
                                    hi_l = min(u_unm, p_q)
                                    if not (lo_l <= total_l <= hi_l):
                                        raise ValueError(
                                            f"{label} 按度量键 {op.measure_term} 分组的未知分组非空计数 {total_l} "
                                            f"超出关联证明可行区间 [{lo_l}, {hi_l}]。"
                                        )
                                if int(parent_val) != len(active_keys):
                                    raise ValueError(
                                        f"{label} 按度量键 {op.measure_term} 分组的 distinct 父基数（{int(parent_val)}）"
                                        f"与可见有效分组成员去重数（{len(active_keys)}）不一致。"
                                    )
                            else:
                                # Pre-state (legacy) feasibility across unknown groups without inventing per-group assignments.
                                allowed_pvs = (
                                    (Fraction(0), Fraction(1), Fraction(2))
                                    if op.missing == "zero"
                                    else (Fraction(0), Fraction(1))
                                )
                                for idx in unknown_indices:
                                    pv_i = part_vals[idx]
                                    if pv_i not in allowed_pvs:
                                        raise ValueError(f"{label} 按度量键 {op.measure_term} 分组的 '__unknown__' 分组[{idx}] 基数非法。")
                                    if pv_i == 2 and type(part_sups[idx]) is int and part_sups[idx] < 2:
                                        raise ValueError(f"{label} 按度量键 {op.measure_term} 分组的 '__unknown__' 分组[{idx}] 基数超过支持数。")
                                delta = int(parent_val) - len(active_keys)
                                n_pos = sum(1 for idx in unknown_indices if part_vals[idx] >= 1)
                                n_two = sum(1 for idx in unknown_indices if part_vals[idx] == 2)
                                unfilt = _operand_is_unfiltered(target_g, oid, rule_scheds)
                                has_all_sups = type(parent_sup) is int and all(type(s) is int for s in part_sups)
                                fsig_cur = _operand_filter_sig(target_g, oid, rule_scheds)
                                msig_cur = (*fsig_cur, op.measure_term or "")
                                exact_q_pair = exact_q_by_fsig.get(fsig_cur)
                                if exact_q_pair is not None:
                                    ex_p_q, ex_g_qs = exact_q_pair
                                    has_exact_q = True
                                elif unfilt and has_all_sups:
                                    assert type(parent_sup) is int
                                    ex_p_q, ex_g_qs = parent_sup, [int(s) for s in part_sups]
                                    has_exact_q = True
                                else:
                                    ex_p_q, ex_g_qs = 0, []
                                    has_exact_q = False
                                sibling_lb = valid_lb_by_fsig.get(fsig_cur)
                                part_exact_qs = exact_part_q_by_fsig.get(fsig_cur)
                                ex_p_q_opt: int | None = (
                                    ex_p_q if has_exact_q else exact_pq_by_fsig.get(fsig_cur)
                                )
                                group_q_lo = [
                                    ex_g_qs[i]
                                    if has_exact_q
                                    else max(
                                        int(part_vals[i]),
                                        sibling_lb[i] if sibling_lb is not None else 0,
                                        part_exact_qs[i] if (part_exact_qs is not None and part_exact_qs[i] is not None) else 0,
                                    )
                                    for i in range(len(parts))
                                ]
                                group_q_hi: list[int | None] = [
                                    ex_g_qs[i]
                                    if has_exact_q
                                    else (
                                        part_exact_qs[i]
                                        if (part_exact_qs is not None and part_exact_qs[i] is not None)
                                        else (part_sups[i] if type(part_sups[i]) is int else None)
                                    )
                                    for i in range(len(parts))
                                ]
                                q_lower = (
                                    ex_p_q
                                    if has_exact_q
                                    else max(
                                        sum(group_q_lo),
                                        ex_p_q_opt or 0,
                                        parent_lb_by_fsig.get(fsig_cur, 0),
                                    )
                                )
                                # Tighten per-group [lo, hi] boxes against parent Q bounds before building DP modes!
                                all_hi_known = all(h is not None for h in group_q_hi)
                                for _ in range(2):
                                    changed_box = False
                                    if all_hi_known:
                                        tot_hi = sum(h for h in group_q_hi if h is not None)
                                        if tot_hi < q_lower:
                                            raise ValueError(
                                                f"{label} 按度量键 {op.measure_term} 分组的分组最大支持总和（{tot_hi}）"
                                                f"小于已证父级计入数下界（{q_lower}）。"
                                            )
                                        for i_b in range(len(parts)):
                                            h_i = group_q_hi[i_b]
                                            assert h_i is not None
                                            min_req = q_lower - (tot_hi - h_i)
                                            if min_req > group_q_lo[i_b]:
                                                group_q_lo[i_b] = min_req
                                                changed_box = True
                                    if ex_p_q_opt is not None:
                                        tot_lo = sum(group_q_lo)
                                        if tot_lo > ex_p_q_opt:
                                            raise ValueError(
                                                f"{label} 按度量键 {op.measure_term} 分组的分组最小计入总和（{tot_lo}）"
                                                f"大于已证父级计入数（{ex_p_q_opt}）。"
                                            )
                                        for i_b in range(len(parts)):
                                            max_rem = ex_p_q_opt - (tot_lo - group_q_lo[i_b])
                                            cur_hi = group_q_hi[i_b]
                                            if cur_hi is None or max_rem < cur_hi:
                                                group_q_hi[i_b] = max_rem
                                                changed_box = True
                                        all_hi_known = all(h is not None for h in group_q_hi)
                                    q_lower = max(q_lower, sum(group_q_lo))
                                    if not changed_box:
                                        break
                                if any(group_q_hi[i_b] is not None and group_q_lo[i_b] > group_q_hi[i_b] for i_b in range(len(parts))):
                                    raise ValueError(f"{label} 按度量键 {op.measure_term} 分组的分组计入数上下界冲突。")
                                u_q_lower = sum(group_q_lo[idx] for idx in unknown_indices)
                                non_u_q_lower = sum(
                                    group_q_lo[j] for j in range(len(parts)) if j not in set(unknown_indices)
                                )
                                non_u_hi_bounded = all(
                                    group_q_hi[j] is not None
                                    for j in range(len(parts))
                                    if j not in set(unknown_indices)
                                )
                                non_u_q_upper = (
                                    sum(
                                        group_q_hi[j]
                                        for j in range(len(parts))
                                        if j not in set(unknown_indices) and group_q_hi[j] is not None
                                    )
                                    if non_u_hi_bounded
                                    else 0
                                )
                                # Constrain per-unknown-group literal/NULL modes using exact valid counts, sibling skip/zero DISTINCT,
                                # and exact per-group DP carrying BOTH minimum and maximum attainable (L, M) counts!
                                _, ex_g_vs = exact_gv_by_msig.get(msig_cur, (None, [None] * len(parts)))
                                sib_skip_pair = dist_skip_by_msig.get(msig_cur)
                                sib_zero_pair = dist_zero_by_msig.get(msig_cur)
                                req_global_lit: bool | None = None
                                req_global_null: bool | None = None
                                if sib_skip_pair is not None:
                                    sp_parent, _ = sib_skip_pair
                                    sp_delta = int(sp_parent) - len(active_keys)
                                    if sp_delta not in (0, 1):
                                        raise ValueError(
                                            f"{label} 同过滤同度量 DISTINCT(skip) 父基数（{int(sp_parent)}）与可见非空去重数冲突。"
                                        )
                                    req_global_lit = sp_delta == 1
                                    if sib_zero_pair is not None:
                                        zp_parent, _ = sib_zero_pair
                                        req_global_null = int(zp_parent - sp_parent) == 1

                                # Each mode tuple: (lit, null, l_lo, l_hi, m_lo, m_hi, q_lo, q_hi)
                                group_modes: list[list[tuple[bool, bool, int, int | None, int, int | None, int, int | None]]] = []
                                for idx in unknown_indices:
                                    pv_i = int(part_vals[idx])
                                    gv_exact = ex_g_vs[idx]
                                    gq_lo_i = group_q_lo[idx]
                                    gq_hi_i = group_q_hi[idx]
                                    skip_lit_i: bool | None = None
                                    zero_null_i: bool | None = None
                                    if sib_skip_pair is not None:
                                        sv_i = int(sib_skip_pair[1][idx])
                                        if sv_i not in (0, 1):
                                            raise ValueError(f"{label} 未知分组[{idx}] 同度量 DISTINCT(skip) 基数非法。")
                                        skip_lit_i = sv_i == 1
                                        if sib_zero_pair is not None:
                                            zv_i = int(sib_zero_pair[1][idx])
                                            zero_null_i = (zv_i - sv_i) == 1
                                    if gv_exact is not None and gq_hi_i is not None and gv_exact > gq_hi_i:
                                        raise ValueError(f"{label} 未知分组[{idx}] 同度量有效计数大于最大可能支持量。")
                                    modes_i: list[tuple[bool, bool, int, int | None, int, int | None, int, int | None]] = []
                                    if (
                                        pv_i == 0
                                        and gq_lo_i == 0
                                        and gv_exact in (None, 0)
                                        and skip_lit_i in (None, False)
                                        and zero_null_i in (None, False)
                                    ):
                                        modes_i.append((False, False, 0, 0, 0, 0, 0, 0))
                                    if (
                                        ((op.missing == "zero" and pv_i == 1) or (op.missing == "skip" and pv_i == 0))
                                        and gv_exact in (None, 0)
                                        and skip_lit_i in (None, False)
                                        and zero_null_i in (None, True)
                                        and (gq_hi_i is None or gq_hi_i >= 1)
                                    ):
                                        m_lo = max(1, gq_lo_i)
                                        if gq_hi_i is None or m_lo <= gq_hi_i:
                                            modes_i.append((False, True, 0, 0, m_lo, gq_hi_i, m_lo, gq_hi_i))
                                    if (
                                        pv_i == 1
                                        and skip_lit_i in (None, True)
                                        and zero_null_i in (None, False)
                                        and (gq_hi_i is None or gq_hi_i >= 1)
                                    ):
                                        l_lo = gv_exact if gv_exact is not None else max(1, gq_lo_i)
                                        l_hi = gv_exact if gv_exact is not None else gq_hi_i
                                        if l_lo >= max(1, gq_lo_i) and (gq_hi_i is None or l_lo <= gq_hi_i) and (l_hi is None or l_lo <= l_hi):
                                            modes_i.append((True, False, l_lo, l_hi, 0, 0, l_lo, l_hi))
                                    if (
                                        ((op.missing == "zero" and pv_i == 2) or (op.missing == "skip" and pv_i == 1))
                                        and skip_lit_i in (None, True)
                                        and zero_null_i in (None, True)
                                        and (gq_hi_i is None or gq_hi_i >= 2)
                                    ):
                                        l_lo = gv_exact if gv_exact is not None else 1
                                        l_hi = gv_exact if gv_exact is not None else (None if gq_hi_i is None else gq_hi_i - 1)
                                        if l_lo >= 1 and (l_hi is None or l_lo <= l_hi):
                                            m_lo = 1 if l_hi is None else max(1, gq_lo_i - l_hi)
                                            m_hi = None if gq_hi_i is None else gq_hi_i - l_lo
                                            q_lo_m = max(2, gq_lo_i, l_lo + m_lo)
                                            if gq_hi_i is None or q_lo_m <= gq_hi_i:
                                                modes_i.append((True, True, l_lo, l_hi, m_lo, m_hi, q_lo_m, gq_hi_i))
                                    if not modes_i:
                                        raise ValueError(
                                            f"{label} 按度量键 {op.measure_term} 分组的未知分组[{idx}] 与同过滤条件兄弟证据冲突。"
                                        )
                                    group_modes.append(modes_i)

                                feasible = False
                                for has_lit in (False, True):
                                    for has_null in ((False, True) if op.missing == "zero" else (False,)):
                                        if int(has_lit) + int(has_null) != delta:
                                            continue
                                        if req_global_lit is not None and has_lit != req_global_lit:
                                            continue
                                        if req_global_null is not None and op.missing == "zero" and has_null != req_global_null:
                                            continue
                                        allowed_per_g = []
                                        possible_g = True
                                        for modes_i in group_modes:
                                            filt_m = [
                                                m
                                                for m in modes_i
                                                if (not m[0] or has_lit)
                                                and (op.missing == "skip" or not m[1] or has_null)
                                            ]
                                            if not filt_m:
                                                possible_g = False
                                                break
                                            allowed_per_g.append(filt_m)
                                        if not possible_g:
                                            continue
                                        ok_jp = True
                                        jp_targets = edge_jps if edge_jps else [None]
                                        for jp in jp_targets:
                                            if jp is None:
                                                flags = {(False, False)}
                                                for filt_m in allowed_per_g:
                                                    flags = {(fl or m[0], fn or m[1]) for fl, fn in flags for m in filt_m}
                                                if not any(
                                                    fl == has_lit and (op.missing == "skip" or fn == has_null)
                                                    for fl, fn in flags
                                                ):
                                                    ok_jp = False
                                                    break
                                                continue
                                            n_in, u_unm = jp.input_fact_rows, jp.unmatched_rows
                                            m_cap = (n_in - u_unm) - non_u_q_lower
                                            if m_cap < 0:
                                                ok_jp = False
                                                break
                                            min_l_req = max(0, q_lower - (n_in - u_unm))
                                            q_u_req = max(0, q_lower - non_u_q_upper) if non_u_hi_bounded else 0
                                            q_u_cap = (ex_p_q_opt - non_u_q_lower) if ex_p_q_opt is not None else None
                                            if min_l_req > u_unm or u_unm + m_cap < q_u_req or (q_u_cap is not None and q_u_cap < q_u_req):
                                                ok_jp = False
                                                break
                                            # Exact assignment DP enforcing ALL of:
                                            #   sum(l_lo) <= u_unm, sum(m_lo) <= m_cap, sum(q_lo) <= q_u_cap,
                                            #   min(u_unm, sum(l_hi)) + min(m_cap, sum(m_hi)) >= q_u_req, sum(q_hi) >= q_u_req!
                                            # Split fixed single-mode groups vs multi-mode ambiguous groups.
                                            fl0 = fm0 = fq0 = 0
                                            fl_hi0: int | None = 0
                                            fm_hi0: int | None = 0
                                            fq_hi0: int | None = 0
                                            saw_l0 = saw_n0 = False
                                            ambig = []
                                            for filt_m in allowed_per_g:
                                                if len(filt_m) == 1:
                                                    ml, mn, llo, lhi, mlo, mhi, qlo, qhi = filt_m[0]
                                                    saw_l0 = saw_l0 or ml
                                                    saw_n0 = saw_n0 or mn
                                                    fl0 += llo
                                                    fm0 += mlo
                                                    fq0 += qlo
                                                    fl_hi0 = None if (fl_hi0 is None or lhi is None) else fl_hi0 + lhi
                                                    fm_hi0 = None if (fm_hi0 is None or mhi is None) else fm_hi0 + mhi
                                                    fq_hi0 = None if (fq_hi0 is None or qhi is None) else fq_hi0 + qhi
                                                else:
                                                    ambig.append(filt_m)
                                            if fl0 > u_unm or fm0 > m_cap or (q_u_cap is not None and fq0 > q_u_cap):
                                                ok_jp = False
                                                break
                                            if not ambig:
                                                att_l = u_unm if fl_hi0 is None else min(u_unm, fl_hi0)
                                                att_m = m_cap if fm_hi0 is None else min(m_cap, fm_hi0)
                                                att_q = (att_l + att_m) if fq_hi0 is None else min(att_l + att_m, fq_hi0)
                                                if not (
                                                    saw_l0 == has_lit
                                                    and (op.missing == "skip" or saw_n0 == has_null)
                                                    and att_l >= min_l_req
                                                    and att_q >= q_u_req
                                                ):
                                                    ok_jp = False
                                                    break
                                                continue
                                            # Check if every ambiguous group is the standard 2-mode pair:
                                            # (False, True, 0, 0, a_i, b_i, a_i, b_i) vs (True, False, a_i, b_i, 0, 0, a_i, b_i)
                                            rem_u = u_unm - fl0
                                            rem_m = m_cap - fm0
                                            rem_q_cap = None if q_u_cap is None else (q_u_cap - fq0)
                                            std_pair = all(
                                                len(fm) == 2
                                                and fm[0][2] == 0
                                                and fm[1][4] == 0
                                                and fm[0][4] == fm[1][2]
                                                and fm[0][5] == fm[1][3]
                                                and fm[0][5] is not None
                                                for fm in ambig
                                            )
                                            if std_pair and fl_hi0 is not None and fm_hi0 is not None and fq_hi0 is not None:
                                                tot_a = sum(fm[0][4] for fm in ambig)
                                                tot_b = sum(fm[0][5] for fm in ambig if fm[0][5] is not None)
                                                if (rem_q_cap is not None and tot_a > rem_q_cap) or (fq_hi0 + tot_b < q_u_req):
                                                    ok_jp = False
                                                    break
                                                lo_a = max(0, tot_a - rem_m)
                                                hi_a = rem_u
                                                # min(u_unm, fl_hi0 + sum_b) >= min_l_req AND
                                                # min(u_unm, fl_hi0 + sum_b) + min(m_cap, fm_hi0 + tot_b - sum_b) >= q_u_req
                                                lo_b = max(0, min_l_req - fl_hi0, q_u_req - m_cap - fl_hi0)
                                                hi_b = u_unm + fm_hi0 + tot_b - q_u_req
                                                if lo_a > hi_a or lo_b > hi_b:
                                                    ok_jp = False
                                                    break
                                                same_ab = all(fm[0][4] == fm[0][5] for fm in ambig)
                                                if same_ab and hi_a <= 50_000:
                                                    lo_x = max(lo_a, lo_b)
                                                    hi_x = min(hi_a, hi_b)
                                                    if lo_x > hi_x:
                                                        ok_jp = False
                                                        break
                                                    mask = (1 << (hi_x + 1)) - 1
                                                    dp_bits: dict[tuple[bool, bool], int] = {(saw_l0, saw_n0): 1}
                                                    for fm in ambig:
                                                        w_i = fm[0][4]
                                                        ndp_bits: dict[tuple[bool, bool], int] = {}
                                                        for (fl, fn), bits in dp_bits.items():
                                                            nk0 = (fl, True)
                                                            ndp_bits[nk0] = ndp_bits.get(nk0, 0) | bits
                                                            if w_i <= hi_x:
                                                                sh = (bits << w_i) & mask
                                                                if sh:
                                                                    nk1 = (True, fn)
                                                                    ndp_bits[nk1] = ndp_bits.get(nk1, 0) | sh
                                                        dp_bits = ndp_bits
                                                        if not dp_bits:
                                                            break
                                                    vmask = mask ^ ((1 << lo_x) - 1) if lo_x > 0 else mask
                                                    if not any(
                                                        fl == has_lit
                                                        and (op.missing == "skip" or fn == has_null)
                                                        and (bits & vmask) != 0
                                                        for (fl, fn), bits in dp_bits.items()
                                                    ):
                                                        ok_jp = False
                                                        break
                                                else:
                                                    # Exact (sum_a, sum_b) reachability pruned by sum_a <= hi_a and sum_b <= hi_b!
                                                    # Note: track (fl, fn, sum_a) -> bitset of reachable sum_b (or set)!
                                                    ab_dp: dict[tuple[bool, bool], set[tuple[int, int]]] = {(saw_l0, saw_n0): {(0, 0)}}
                                                    for fm in ambig:
                                                        a_i = fm[0][4]
                                                        b_i = fm[0][5]
                                                        assert b_i is not None
                                                        nab_dp: dict[tuple[bool, bool], set[tuple[int, int]]] = {}
                                                        for (fl, fn), pairs in ab_dp.items():
                                                            b0 = nab_dp.setdefault((fl, True), set())
                                                            b0.update(pairs)
                                                            if a_i <= hi_a and b_i <= hi_b:
                                                                b1 = nab_dp.setdefault((True, fn), set())
                                                                for sa, sb in pairs:
                                                                    nsa, nsb = sa + a_i, sb + b_i
                                                                    if nsa <= hi_a and nsb <= hi_b:
                                                                        b1.add((nsa, nsb))
                                                        ab_dp = nab_dp
                                                        if not ab_dp:
                                                            break
                                                    if not any(
                                                        fl == has_lit
                                                        and (op.missing == "skip" or fn == has_null)
                                                        and any(lo_a <= sa <= hi_a and lo_b <= sb <= hi_b for sa, sb in pairs)
                                                        for (fl, fn), pairs in ab_dp.items()
                                                    ):
                                                        ok_jp = False
                                                        break
                                            else:
                                                # General exact DP carrying (fl, fn, l_lo, m_lo) -> max (att_l_hi, att_m_hi, att_q_hi)
                                                # Using tuple set of (l_lo, m_lo, q_lo, min(u, l_hi), min(m_cap, m_hi), min(q_u_req, q_hi))
                                                init_state = (
                                                    fl0,
                                                    fm0,
                                                    fq0,
                                                    u_unm if fl_hi0 is None else min(u_unm, fl_hi0),
                                                    m_cap if fm_hi0 is None else min(m_cap, fm_hi0),
                                                    q_u_req if fq_hi0 is None else min(q_u_req, fq_hi0),
                                                )
                                                gdp: dict[tuple[bool, bool], set[tuple[int, int, int, int, int, int]]] = {
                                                    (saw_l0, saw_n0): {init_state}
                                                }
                                                for fm in ambig:
                                                    ngdp: dict[tuple[bool, bool], set[tuple[int, int, int, int, int, int]]] = {}
                                                    for (fl, fn), st_set in gdp.items():
                                                        for cl, cm, cq, clh, cmh, cqh in st_set:
                                                            for ml, mn, llo, lhi, mlo, mhi, qlo, qhi in fm:
                                                                nl, nm, nq = cl + llo, cm + mlo, cq + qlo
                                                                if nl <= u_unm and nm <= m_cap and (q_u_cap is None or nq <= q_u_cap):
                                                                    nlh = u_unm if lhi is None else min(u_unm, clh + lhi)
                                                                    nmh = m_cap if mhi is None else min(m_cap, cmh + mhi)
                                                                    nqh = q_u_req if qhi is None else min(q_u_req, cqh + qhi)
                                                                    ngdp.setdefault((fl or ml, fn or mn), set()).add(
                                                                        (nl, nm, nq, nlh, nmh, nqh)
                                                                    )
                                                    gdp = ngdp
                                                    if not gdp:
                                                        break
                                                if not any(
                                                    fl == has_lit
                                                    and (op.missing == "skip" or fn == has_null)
                                                    and any(
                                                        nlh >= min_l_req and min(nlh + nmh, nqh) >= q_u_req
                                                        for _, _, _, nlh, nmh, nqh in st_set
                                                    )
                                                    for (fl, fn), st_set in gdp.items()
                                                ):
                                                    ok_jp = False
                                                    break
                                        if ok_jp:
                                            feasible = True
                                            break
                                    if feasible:
                                        break
                                if not feasible:
                                    raise ValueError(
                                        f"{label} 按度量键 {op.measure_term} 分组的 distinct 父基数（{int(parent_val)}）"
                                        "与可见分组及关联证明可行范围不一致。"
                                    )
                        elif int(parent_val) != len(active_keys):
                            raise ValueError(
                                f"{label} 按度量键 {op.measure_term} 分组的 distinct 父基数（{int(parent_val)}）"
                                f"与可见有效分组成员去重数（{len(active_keys)}）不一致。"
                            )
            _verify_cross_operand_states(target_g, parent_vals, parent_sup_map, parent_q_map, parent_v_map, rule_scheds, label)
            for idx, row in enumerate(parts):
                row_sup = row.get("support") if isinstance(row.get("support"), dict) else None
                _verify_cross_operand_states(
                    target_g, group_val_maps[idx], row_sup, group_q_maps[idx], group_v_maps[idx], rule_scheds, f"{label}.part[{idx}]"
                )

        def _verify_fact_backed_tse(
            target_rid: str,
            target_g: DefinitionGraph,
            target_fp: str,
            target_res: ExecutionResultV2,
            target_as_of: datetime | None,
        ) -> None:
            nonlocal tse_assurance
            tmat = target_res.replay_material
            if "metric_ref_values" in tmat:
                raise ValueError(f"事实型执行回执 {target_rid} 不得携带 replay_material.metric_ref_values。")
            if not target_res.assurance.fact_proofs:
                raise ValueError(f"发布 {target_rid} 的事实型执行结果必须保留完整的逐事实 fact_proofs（含 L1）。")
            if "proof_digest" not in tmat or type(tmat["proof_digest"]) is not str or not _SHA256_HEX_RE.fullmatch(tmat["proof_digest"]):
                raise ValueError(f"发布 {target_rid} 缺少有效的规范 proof_digest 封缄摘要。")
            if "scope_filters" not in tmat:
                raise ValueError(f"发布 {target_rid} 的 replay_material 缺少必需的 scope_filters 键。")
            if "fact_proofs" not in tmat or "statement_digests" not in tmat:
                raise ValueError(f"发布 {target_rid} 的 replay_material 缺少必需的 fact_proofs 或 statement_digests 镜像。")
            dec_raw = tmat.get("decision")
            if not isinstance(dec_raw, dict):
                raise ValueError(f"发布 {target_rid} 的 replay_material 缺少有效的 PushdownDecision decision。")
            try:
                dec_obj = PushdownDecision.model_validate(dec_raw)
            except ValidationError as exc:
                raise ValueError(f"发布 {target_rid} 的 decision 格式非法：{exc.errors()[0]['msg']}") from None
            if digest(dec_raw) != digest(dec_obj.wire()):
                raise ValueError(f"发布 {target_rid} 的 decision 线格式非规范（禁止前后空白、缺省或额外字段）。")
            scope_raw = tmat["scope_filters"]
            scope_expr_obj: PredicateExpr | None = None
            if scope_raw is not None:
                try:
                    scope_expr_obj = PredicateExpr.model_validate(scope_raw)
                except ValidationError as exc:
                    raise ValueError(f"发布 {target_rid} 的 scope_filters 非法：{exc.errors()[0]['msg']}") from None
                if digest(scope_raw) != digest(scope_expr_obj.wire()):
                    raise ValueError(f"发布 {target_rid} 的 scope_filters 线格式非规范。")
            p_in = tmat.get("proof_inputs")
            if not isinstance(p_in, dict) or set(p_in) != set(target_g.facts):
                raise ValueError(f"发布 {target_rid} 缺少覆盖全部事实的有效 proof_inputs。")
            for f_id, f_val in p_in.items():
                if not isinstance(f_val, dict):
                    raise ValueError(f"发布 {target_rid} 事实 {f_id} 的 proof_inputs 条目必须为字典。")
                if f_val.get("knowledge_cutoff") is not None:
                    _parse_strict_tz_datetime(f_val["knowledge_cutoff"], f"{target_rid}.{f_id}.knowledge_cutoff")
            if tse_assurance is None:
                tse_assurance = importlib.import_module("app.tally.tse.assurance")
            try:
                req_v2 = ExecutionRequestV2(
                    release_id=target_rid,
                    purpose=p_purpose,
                    period=closure.period,
                    reference_period=closure.period if p_side == "reference" else None,
                    as_of=target_as_of,
                    groups=p_groups,
                    scope_filters=scope_expr_obj,
                    display=self.replay_displays.get(target_rid),
                    requested_assurance=target_res.assurance.requested_level,
                )
                tse_assurance.verify_replay_proofs(
                    target_g, req_v2, target_res, side=p_side, release_fingerprint=target_fp,
                )
            except Refusal as exc:
                raise ValueError(f"发布 {target_rid} 未通过权威 TSE 离线回放核验（{exc.code}）：{exc.message}") from None
            except (ValidationError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
                raise ValueError(f"发布 {target_rid} 离线回放核验失败：{exc}") from None

        for rid in [*self.dag.topological_releases, parent_rel.release_id]:
            is_parent = rid == parent_rel.release_id
            rel = parent_rel if is_parent else self.dag.resolved_releases[rid]
            g = rel.definition
            res = self.parent_result if is_parent else self.child_results[rid]
            mat = res.replay_material
            g_fp = digest(g.wire())

            if p_purpose not in g.binding.uses:
                raise ValueError(f"发布 {rid} 未授权用途 {p_purpose}。")
            if g.lifecycle != "published" and p_purpose != "explore":
                raise ValueError(f"草稿发布 {rid} 仅允许 explore 用途，禁止用于 {p_purpose}。")
            achieved_rank = _ASSURANCE_RANK[res.assurance.achieved_level]
            requested_rank = _ASSURANCE_RANK[res.assurance.requested_level]
            if achieved_rank < requested_rank:
                raise ValueError(
                    f"发布 {rid} 实际完整度 {res.assurance.achieved_level} 低于请求门槛 {res.assurance.requested_level}。"
                )
            if g.lifecycle == "published":
                floor_rank = _ASSURANCE_RANK[g.assurance.minimum_publish_level]
                if requested_rank < floor_rank or achieved_rank < floor_rank:
                    raise ValueError(
                        f"已发布指标 {rid} 要求最低 {g.assurance.minimum_publish_level}，"
                        f"不得以请求 {res.assurance.requested_level}/实际 {res.assurance.achieved_level} 出具。"
                    )
            if res.parent_total is None:
                raise ValueError(f"发布 {rid} 缺少已证 parent_total。")
            res_total = _safe_number(res.parent_total, f"发布 {rid} 的 parent_total")
            if mat.get("release_id") != rid or mat.get("release_fingerprint") != rel.fingerprint or mat.get("graph_fingerprint") != g_fp:
                raise ValueError(f"发布 {rid} 的 replay_material 发布身份或图摘要与 MetricDagBundle 不一致。")
            if mat.get("period") != closure.period.wire():
                raise ValueError(f"发布 {rid} 的期间与 watermark_closure 不一致。")
            if mat.get("actor_domain") != p_actor or mat.get("groups") != p_groups:
                raise ValueError(f"发布 {rid} 的 actor_domain 或 groups 与父结果不一致。")
            r_side = mat.get("side", "target")
            r_purpose = mat.get("purpose")
            if type(r_side) is not str or r_side != p_side or type(r_purpose) is not str or r_purpose != p_purpose:
                raise ValueError(f"发布 {rid} 的 side 或 purpose 与父结果不一致。")
            if digest(mat.get("scope_filters")) != p_scope_digest:
                raise ValueError(f"发布 {rid} 的 scope_filters 与父结果不一致。")
            c_as_of = None if mat.get("as_of") is None else _parse_strict_tz_datetime(mat.get("as_of"), f"{rid}.as_of")
            if (c_as_of is None) != (closure.as_of is None) or (
                c_as_of is not None and closure.as_of is not None and c_as_of.astimezone(UTC) != closure.as_of.astimezone(UTC)
            ):
                raise ValueError(f"发布 {rid} 的 as_of 与 watermark_closure 不一致。")

            # Exact source pin map matching tse/planning.py:v2_source_requirements + child union!
            pins = mat.get("source_pins")
            if not isinstance(pins, dict) or not pins:
                raise ValueError(f"发布 {rid} 缺少有效 source_pins。")
            if any(type(k) is not str or not k.strip() or type(v) is not str or not v.strip() for k, v in pins.items()):
                raise ValueError(f"发布 {rid} 的 source_pins 包含非法或空字符串键/值。")
            expected_pins: dict[str, str | None] = _expected_release_source_map(rel)
            for child_rid in sorted(direct_children[rid]):
                for sid, cpin in verified_pins[child_rid].items():
                    if sid in expected_pins and expected_pins[sid] is not None and expected_pins[sid] != cpin:
                        raise ValueError(f"发布 {rid} 与子发布 {child_rid} 在来源 {sid} 上固定快照冲突。")
                    expected_pins[sid] = cpin
                if achieved_rank > _ASSURANCE_RANK[self.child_results[child_rid].assurance.achieved_level]:
                    raise ValueError(f"发布 {rid} 的实际完整度不得高于直接子发布 {child_rid}。")
            if set(pins) != set(expected_pins):
                raise ValueError(
                    f"发布 {rid} 的 source_pins 来源集合与必需本地及子发布来源集合不完全一致"
                    f"（期望 {sorted(expected_pins)}，实际 {sorted(pins)}）。"
                )
            for sid, fixed_pin in expected_pins.items():
                if fixed_pin is not None and pins[sid] != fixed_pin:
                    raise ValueError(f"发布 {rid} 的来源 {sid} 快照凭据与固定快照 {fixed_pin} 不一致。")
            verified_pins[rid] = dict(pins)

            # Authoritative TSE cryptographic offline replay verification for ALL fact-backed releases (L1/L2/L3)!
            if not g.scalar_only and set(res.parent_operands) != set(g.operands):
                raise ValueError(f"发布 {rid} 的 parent_operands 键集与定义图操作数集合不一致。")
            has_metric_ref = any(fn.op == "metric_ref" for fn in g.formulas.values())
            proof_mat = mat
            if g.facts:
                fact_backed_rids.add(rid)
                if has_metric_ref:
                    expected_hybrid_rids.add(rid)
                    if rid not in self.hybrid_local_results:
                        raise ValueError(f"混合复合发布 {rid} 必须提供局部事实执行回执 hybrid_local_results[{rid!r}]。")
                    local_res = self.hybrid_local_results[rid]
                    local_mat = local_res.replay_material
                    local_g = local_fact_subgraph(g)
                    local_fp = digest(local_g.wire())
                    local_as_of = (
                        None
                        if local_mat.get("as_of") is None
                        else _parse_strict_tz_datetime(local_mat.get("as_of"), f"{rid}.local.as_of")
                    )
                    if (local_as_of is None) != (c_as_of is None) or (
                        local_as_of is not None
                        and c_as_of is not None
                        and local_as_of.astimezone(UTC) != c_as_of.astimezone(UTC)
                    ):
                        raise ValueError(f"混合复合发布 {rid} 的局部回执 as_of 与发布不一致。")
                    if (
                        local_mat.get("actor_domain") != p_actor
                        or local_mat.get("groups") != p_groups
                        or local_mat.get("side") != p_side
                        or local_mat.get("purpose") != p_purpose
                        or local_mat.get("period") != closure.period.wire()
                        or digest(local_mat.get("scope_filters")) != p_scope_digest
                    ):
                        raise ValueError(f"混合复合发布 {rid} 的局部回执执行坐标与父结果不一致。")
                    if local_res.assurance.requested_level != res.assurance.requested_level:
                        raise ValueError(f"混合复合发布 {rid} 的局部回执请求完整度与发布不一致。")
                    if _ASSURANCE_RANK[local_res.assurance.achieved_level] < achieved_rank:
                        raise ValueError(f"混合复合发布 {rid} 的实际完整度不得高于其局部事实回执完整度。")
                    if local_res.assurance.fact_proofs != res.assurance.fact_proofs:
                        raise ValueError(f"混合复合发布 {rid} 的 fact_proofs 与局部事实回执不一致。")
                    if set(local_res.parent_operands) != set(g.operands):
                        raise ValueError(f"混合复合发布 {rid} 的局部回执 parent_operands 键集与图定义局部操作数不一致。")
                    if local_res.parent_operands != res.parent_operands:
                        raise ValueError(f"混合复合发布 {rid} 的 parent_operands 与局部事实回执不一致。")
                    if local_res.parent_total is None:
                        raise ValueError(f"混合复合发布 {rid} 的局部回执缺少已证 parent_total。")
                    local_total_val = _safe_number(local_res.parent_total, f"{rid}.local.parent_total")
                    expected_local_sum = sum(
                        (_safe_number(local_res.parent_operands[oid], f"{rid}.local.{oid}") for oid in sorted(g.operands)),
                        Fraction(),
                    )
                    if exact(local_total_val) != exact(_safe_number(expected_local_sum, f"{rid}.local.sum")):
                        raise ValueError(f"混合复合发布 {rid} 的局部回执 parent_total 与局部操作数精确汇总不一致。")
                    if p_groups:
                        for lrow in local_res.full_partitions:
                            lops = lrow.get("operands") if isinstance(lrow, dict) else None
                            lval = lrow.get("value") if isinstance(lrow, dict) else None
                            if not isinstance(lops, dict) or set(lops) != set(g.operands) or lval is None:
                                raise ValueError(f"混合复合发布 {rid} 的局部回执分区行操作数或 value 不完整。")
                            lrow_sum = sum(
                                (_safe_number(lops[oid], f"{rid}.local.part.{oid}") for oid in sorted(g.operands)),
                                Fraction(),
                            )
                            if exact(_safe_number(lval, f"{rid}.local.part.value")) != exact(
                                _safe_number(lrow_sum, f"{rid}.local.part.sum")
                            ):
                                raise ValueError(f"混合复合发布 {rid} 的局部回执分区行 value 与操作数汇总不一致。")
                    local_pins = local_mat.get("source_pins")
                    if not isinstance(local_pins, dict) or any(pins.get(sid) != pin for sid, pin in local_pins.items()):
                        raise ValueError(f"混合复合发布 {rid} 的局部回执 source_pins 与合并来源向量冲突。")
                    _verify_fact_backed_tse(rid, local_g, local_fp, local_res, local_as_of)
                    _verify_grouped_operand_reconciliation(g, local_res, f"混合复合发布 {rid} 的局部回执")
                    proof_mat = local_mat
                else:
                    _verify_fact_backed_tse(rid, g, rel.fingerprint, res, c_as_of)
                    if p_groups:
                        for prow in res.full_partitions:
                            pops = prow.get("operands") if isinstance(prow, dict) else None
                            if not isinstance(pops, dict) or set(pops) != set(g.operands):
                                raise ValueError(f"发布 {rid} 的分区行操作数键集与定义图不一致。")
                    _verify_grouped_operand_reconciliation(g, res, f"发布 {rid}")

            # Bottom-up bounded domain-checked arithmetic for EVERY non-scalar release!
            rule_scheds_map = proof_mat.get("rule_schedules") if isinstance(proof_mat.get("rule_schedules"), dict) else None
            if not g.scalar_only:
                parent_sup = proof_mat.get("parent_support") if isinstance(proof_mat.get("parent_support"), dict) else None
                vals: dict[str, Fraction] = {}
                for oid, op in g.operands.items():
                    if oid not in res.parent_operands:
                        raise ValueError(f"发布 {rid} 缺少局部操作数 {oid} 的父值。")
                    val = _safe_number(res.parent_operands[oid], f"{rid}.{oid}")
                    sup = parent_sup.get(op.fact_id) if parent_sup is not None else None
                    vals[oid] = _validate_operand_val(g, oid, val, sup, f"发布 {rid}", rule_scheds_map)
                for nid in g.topological_order():
                    if nid in vals:
                        continue
                    fn = g.formulas[nid]
                    if fn.op == "metric_ref":
                        assert fn.metric_ref is not None
                        vals[nid] = verified_totals[fn.metric_ref.release_id]
                    elif fn.op == "constant":
                        vals[nid] = _safe_number(fn.constant_value, f"{rid}.{nid}")
                    else:
                        terms = [vals[c] for c in fn.inputs]
                        if fn.op == "add":
                            out = sum(terms, Fraction())
                        elif fn.op == "subtract":
                            out = terms[0] - terms[1]
                        elif fn.op == "multiply":
                            out = prod(terms, start=Fraction(1))
                        elif fn.op == "divide":
                            legal = terms[1] > 0 if fn.denominator == "positive" else terms[1] != 0
                            if not legal:
                                raise ValueError(f"发布 {rid} 公式节点 {nid} 分母不满足适用域。")
                            out = terms[0] / terms[1]
                        else:
                            raise ValueError(f"未知公式算子 {fn.op}。")
                        _safe_number(out, f"{rid}.{nid}")
                        vals[nid] = out
                if exact(vals[g.output]) != exact(res_total):
                    raise ValueError(f"发布 {rid} 的 parent_total 与其操作数及子发布精确公式重算结果不一致。")
            if not has_metric_ref and "metric_ref_values" in mat:
                raise ValueError(f"非跨指标发布 {rid} 不得携带 replay_material.metric_ref_values。")
            if not p_groups and res.full_partitions:
                raise ValueError(f"发布 {rid} 未请求分组（groups=[]），不得返回非空 full_partitions。")
            if has_metric_ref and ("metric_ref_values" in mat or res.full_partitions):
                expected_ref_vals = {
                    nid: exact(verified_totals[fn.metric_ref.release_id])
                    for nid, fn in g.formulas.items()
                    if fn.op == "metric_ref" and fn.metric_ref is not None
                }
                got_ref_vals = mat.get("metric_ref_values")
                if not isinstance(got_ref_vals, dict) or got_ref_vals != expected_ref_vals:
                    raise ValueError(
                        f"复合发布 {rid} 的 replay_material.metric_ref_values 与已证子指标父值不一致。"
                    )

            # Build & verify per-group values for bottom-up grouped composite reconciliation!
            rel_group_vals: dict[tuple[tuple[str, Any], ...], Fraction | None] = {}
            if p_groups and not g.scalar_only:
                expected_gkeys = set(p_groups)
                if not has_metric_ref:
                    for prow in res.full_partitions:
                        if not isinstance(prow, dict) or not isinstance(prow.get("groups"), dict) or set(prow["groups"]) != expected_gkeys:
                            raise ValueError(f"发布 {rid} 的分区行缺少完整的 groups 键集。")
                        gsig = _group_sig(prow["groups"], f"发布 {rid}")
                        if gsig in rel_group_vals:
                            raise ValueError(f"发布 {rid} 的分区行存在重复的分组成员键。")
                        _check_typed_members(prow, f"发布 {rid}")
                        pops = prow.get("operands")
                        if not isinstance(pops, dict) or set(pops) != set(g.operands):
                            raise ValueError(f"发布 {rid} 的分区行操作数键集与定义图不一致。")
                        leaf_ops = {oid: _safe_number(pops[oid], f"{rid}.part.{oid}") for oid in sorted(g.operands)}
                        leaf_sup = prow.get("support") if isinstance(prow.get("support"), dict) else None
                        exp_leaf_val = _eval_group_formula(g, leaf_ops, leaf_sup, gsig, f"{rid}.part", rule_scheds_map)
                        if "value" not in prow:
                            raise ValueError(f"发布 {rid} 的分区行缺少显式 value 键（零分母亦须显式置为 null）。")
                        got_leaf_val = prow["value"]
                        if exp_leaf_val is None:
                            if got_leaf_val is not None:
                                raise ValueError(f"发布 {rid} 分区行无合法求值结果但给出了非空 value。")
                        else:
                            if got_leaf_val is None or exact(_safe_number(got_leaf_val, f"{rid}.part.value")) != exact(exp_leaf_val):
                                raise ValueError(f"发布 {rid} 的分区行 value 与分区操作数精确公式重算结果不一致。")
                        rel_group_vals[gsig] = exp_leaf_val
                else:
                    local_part_ops: dict[tuple[tuple[str, Any], ...], dict[str, Fraction]] = {}
                    local_part_sups: dict[tuple[tuple[str, Any], ...], dict[str, int] | None] = {}
                    if g.facts:
                        for lrow in self.hybrid_local_results[rid].full_partitions:
                            if not isinstance(lrow, dict) or not isinstance(lrow.get("groups"), dict) or set(lrow["groups"]) != expected_gkeys:
                                raise ValueError(f"混合复合发布 {rid} 的局部回执分区行缺少完整 groups 键集。")
                            lsig = _group_sig(lrow["groups"], f"混合发布 {rid} 局部回执")
                            if lsig in local_part_ops:
                                raise ValueError(f"混合复合发布 {rid} 的局部回执分区行存在重复成员键。")
                            _check_typed_members(lrow, f"混合发布 {rid} 局部回执")
                            local_part_ops[lsig] = {
                                oid: _safe_number(lrow["operands"][oid], f"{rid}.local.part.{oid}")
                                for oid in sorted(g.operands)
                            }
                            local_part_sups[lsig] = lrow.get("support") if isinstance(lrow.get("support"), dict) else None
                    child_gkey_sets = [set(verified_group_values[c_rid]) for c_rid in sorted(direct_children[rid])]
                    if g.facts:
                        child_gkey_sets.append(set(local_part_ops))
                    expected_common_gsigs = set.intersection(*child_gkey_sets) if child_gkey_sets else set()
                    for prow in res.full_partitions:
                        if not isinstance(prow, dict) or not isinstance(prow.get("groups"), dict) or set(prow["groups"]) != expected_gkeys:
                            raise ValueError(f"复合发布 {rid} 的分区行缺少完整的 groups 键集。")
                        gsig = _group_sig(prow["groups"], f"复合发布 {rid}")
                        if gsig in rel_group_vals:
                            raise ValueError(f"复合发布 {rid} 的分区行存在重复的分组成员键。")
                        _check_typed_members(prow, f"复合发布 {rid}")
                        if gsig not in expected_common_gsigs:
                            raise ValueError(f"复合发布 {rid} 的分区行引用了不存在于全部依赖子分区中的幽灵成员。")
                        if "operands" in prow:
                            hops = prow["operands"]
                            if g.facts:
                                if not isinstance(hops, dict) or set(hops) != set(g.operands):
                                    raise ValueError(f"混合复合发布 {rid} 的分区行 operands 键集与局部操作数不一致。")
                                for oid in sorted(g.operands):
                                    if exact(_safe_number(hops[oid], f"{rid}.part.op.{oid}")) != exact(local_part_ops[gsig][oid]):
                                        raise ValueError(f"混合复合发布 {rid} 的分区行 operands.{oid} 与局部回执分区证明不一致。")
                            elif hops != {}:
                                raise ValueError(f"纯复合发布 {rid} 的分区行不得携带非空 operands。")
                        exp_row_val = _eval_group_formula(
                            g,
                            local_part_ops[gsig] if g.facts else {},
                            local_part_sups[gsig] if g.facts else None,
                            gsig,
                            f"{rid}.part",
                            rule_scheds_map,
                        )
                        if "value" not in prow:
                            raise ValueError(f"复合发布 {rid} 的分区行缺少显式 value 键（零分母亦须显式置为 null）。")
                        got_raw_val = prow["value"]
                        if exp_row_val is None:
                            if got_raw_val is not None:
                                raise ValueError(f"复合发布 {rid} 分区行无合法求值结果但给出了非空 value。")
                        else:
                            if got_raw_val is None or exact(_safe_number(got_raw_val, f"{rid}.part.value")) != exact(exp_row_val):
                                raise ValueError(f"复合发布 {rid} 的分区行 value 与子分区精确公式重算结果不一致。")
                        rel_group_vals[gsig] = exp_row_val
                    if set(rel_group_vals) != expected_common_gsigs:
                        raise ValueError(f"复合发布 {rid} 的 full_partitions 必须精确覆盖全部对齐子分组成员，不得遗漏。")
            verified_group_values[rid] = rel_group_vals
            verified_totals[rid] = res_total

            # Verify watermark provenance matching tse/assurance.py:_verify_watermark exactly!
            if not is_parent or g.facts:
                if not is_parent:
                    dep = dep_by_rid[rid]
                    if (
                        dep.object_id != g.object_id
                        or dep.version != rel.version
                        or dep.release_fingerprint != rel.fingerprint
                        or dep.graph_fingerprint != g_fp
                    ):
                        raise ValueError(f"依赖凭据 {rid} 与 MetricDagBundle 身份或图摘要不匹配。")
                    if dep.unit != resolved_units[rid]:
                        raise ValueError(f"依赖凭据 {rid} 的单位 {dep.unit!r} 与已解析单位 {resolved_units[rid]!r} 不一致。")
                    if set(dep.referenced_nodes) != edges_by_target[rid]:
                        raise ValueError(f"依赖凭据 {rid} 的 referenced_nodes 与 DAG 实际引用边不一致。")
                    if res.assurance.achieved_level != dep.achieved_level:
                        raise ValueError(f"子发布 {rid} 的实际完整度与 watermark_closure 记录不一致。")
                    if exact(res_total) != exact(_safe_number(dep.parent_total, f"dep.{rid}.parent_total")):
                        raise ValueError(f"子发布 {rid} 的 parent_total 与 watermark_closure 记录不一致。")
                    if pins != dep.source_pins:
                        raise ValueError(f"子发布 {rid} 的 source_pins 与 watermark_closure 记录不一致。")
                    claimed_wm = dep.latest_closed_watermark
                    wm_label = f"子发布 {rid}"
                else:
                    if closure.parent_local_achieved_level != self.hybrid_local_results[rid].assurance.achieved_level:
                        raise ValueError(f"混合父发布 {rid} 的 parent_local_achieved_level 与局部回执实际完整度不一致。")
                    claimed_wm = closure.parent_local_watermark
                    wm_label = f"混合父发布 {rid}"

                proven_wms: list[tuple[datetime, int]] = []
                wm_ctrls_by_fact: dict[str, list[Any]] = {}
                if res.assurance.requested_level != "L1":
                    for ctrl in g.assurance.batch_controls:
                        if ctrl.watermark_column:
                            wm_ctrls_by_fact.setdefault(ctrl.fact_id, []).append(ctrl)
                has_missing_wm = any(fid not in wm_ctrls_by_fact for fid in g.facts)
                if not is_parent and any(verified_watermarks[c] is None for c in direct_children[rid]):
                    has_missing_wm = True
                if wm_ctrls_by_fact:
                    proof_inputs = proof_mat.get("proof_inputs")
                    dialects = proof_mat.get("source_dialects")
                    local_expected_pins = proof_mat.get("source_pins") if isinstance(proof_mat.get("source_pins"), dict) else pins
                    if not isinstance(proof_inputs, dict) or not isinstance(dialects, dict):
                        if claimed_wm is not None:
                            raise ValueError(f"{wm_label} 声称闭合水位但缺少 proof_inputs 或 source_dialects 证明。")
                        has_missing_wm = True
                    else:
                        if set(dialects) != set(local_expected_pins) or any(type(v) is not str or v not in _VALID_DIALECTS for v in dialects.values()):
                            raise ValueError(f"{wm_label} 的 source_dialects 键集或方言非法。")
                        for fid, expected_ctrls in sorted(wm_ctrls_by_fact.items()):
                            f_in = proof_inputs.get(fid)
                            if not isinstance(f_in, dict):
                                has_missing_wm = True
                                continue
                            ctrls_raw = f_in.get("controls")
                            wm_types_list = f_in.get("watermark_types")
                            kc_raw = f_in.get("knowledge_cutoff")
                            if not isinstance(ctrls_raw, list) or not isinstance(wm_types_list, list) or kc_raw is None:
                                if claimed_wm is not None:
                                    raise ValueError(f"{wm_label} 事实 {fid} 缺少完整的 controls / watermark_types / knowledge_cutoff。")
                                has_missing_wm = True
                                continue
                            cutoff_utc = _parse_strict_tz_datetime(kc_raw, f"{rid}.{fid}.knowledge_cutoff").astimezone(UTC)
                            if as_of_utc is not None and cutoff_utc > as_of_utc:
                                raise ValueError(f"{wm_label} 的水位 knowledge_cutoff 晚于 as_of。")
                            wm_entries = [
                                e for e in ctrls_raw
                                if isinstance(e, list) and len(e) == 3 and isinstance(e[0], dict) and e[0].get("watermark_column")
                            ]
                            if len(wm_entries) != len(expected_ctrls) or len(wm_types_list) != len(expected_ctrls):
                                raise ValueError(
                                    f"{wm_label} 事实 {fid} 的水位控制条目或类型数与已登记 BatchControlRef 不一一对应。"
                                )
                            for entry, ctrl, col_types in zip(wm_entries, expected_ctrls, wm_types_list, strict=True):
                                if digest(entry[0]) != digest(ctrl.wire()) or not isinstance(col_types, dict):
                                    raise ValueError(f"{wm_label} 事实 {fid} 存在未登记或顺序不匹配的水位控制条目。")
                                dialect = dialects[ctrl.source_id]
                                closed_col = ctrl.watermark_closed_at_col or ctrl.watermark_column
                                expected_cols = {ctrl.watermark_column, closed_col}
                                if set(col_types) != expected_cols or any(type(v) is not str or not v.strip() for v in col_types.values()):
                                    raise ValueError(
                                        f"{wm_label} 事实 {fid} 的 watermark_types 必须精确包含已登记水位列及有效类型声明。"
                                    )
                                fb = g.binding.facts[fid]
                                if ctrl.source_id == fb.source_id and (
                                    ctrl.table is None or ctrl.table.strip().casefold() == fb.table.strip().casefold()
                                ):
                                    for c_name in expected_cols:
                                        if c_name in fb.physical_types and col_types[c_name].strip().upper() != fb.physical_types[c_name].strip().upper():
                                            raise ValueError(
                                                f"{wm_label} 事实 {fid} 的水位列 {c_name} 类型与物理绑定声明冲突。"
                                            )
                                if dialect != "sqlite":
                                    families = {_sql_storage_family(col_types[c]) for c in expected_cols}
                                    if len(families) != 1 or not families <= {"date", "timestamp"}:
                                        raise ValueError(f"{wm_label} 事实 {fid} 的非 SQLite 水位列类型族必须为一致的 date 或 timestamp。")
                                    if len({_is_native_instant(dialect, col_types[c]) for c in expected_cols}) != 1:
                                        raise ValueError(f"{wm_label} 事实 {fid} 的水位列必须使用一致的绝对时刻或墙钟语义。")
                                mark_type = col_types[ctrl.watermark_column]
                                closed_type = col_types[closed_col]
                                mark_ns = _parse_control_instant_ns(entry[1], closure.calendar, dialect, mark_type, f"{rid}.{fid}.mark")
                                closed_ns = _parse_control_instant_ns(entry[2], closure.calendar, dialect, closed_type, f"{rid}.{fid}.closed")
                                deadline_ns = (boundary_utc + timedelta(minutes=ctrl.max_lateness_minutes), 0)
                                boundary_ns = (boundary_utc, 0)
                                cutoff_ns = (cutoff_utc, 0)
                                if not (boundary_ns <= mark_ns <= closed_ns and closed_ns >= deadline_ns):
                                    raise ValueError(f"{wm_label} 事实 {fid} 的水位 mark/closed 未满足期间边界与迟报窗口要求。")
                                if closed_ns > cutoff_ns:
                                    raise ValueError(f"{wm_label} 事实 {fid} 的水位 closed 晚于 knowledge_cutoff。")
                                if as_of_utc is not None and closed_ns > (as_of_utc, 0):
                                    raise ValueError(f"{wm_label} 事实 {fid} 的水位 closed 晚于 as_of。")
                                proven_wms.append(closed_ns)
                if not is_parent:
                    for child_rid in sorted(direct_children[rid]):
                        c_wm = verified_watermarks[child_rid]
                        if c_wm is not None:
                            proven_wms.append(c_wm)

                if has_missing_wm or not proven_wms:
                    if claimed_wm is not None:
                        raise ValueError(f"{wm_label} 缺少完整控制水位证明，不得声称闭合水位。")
                    verified_watermarks[rid] = None
                else:
                    expected_wm_dt, _ = min(proven_wms)
                    if claimed_wm is None or claimed_wm.astimezone(UTC) != expected_wm_dt:
                        raise ValueError(
                            f"{wm_label} 的闭合水位与控制证明回执中的闭合水位 {expected_wm_dt.isoformat()} 不一致。"
                        )
                    verified_watermarks[rid] = min(proven_wms)

        if set(self.hybrid_local_results) != expected_hybrid_rids:
            raise ValueError("hybrid_local_results 的键集必须精确等于 DAG 中包含局部事实的混合复合发布集合。")
        if not set(self.replay_displays) <= fact_backed_rids:
            raise ValueError("replay_displays 只能指向 DAG 中已包含事实执行的发布。")
        assert exact(verified_totals[parent_rel.release_id]) == exact(parent_total_val)
        return self


class AnalysisGoal(Contract):
    """Goal-driven input to the Phase 3 TAE bounded method planner."""

    goal: AnalysisGoalKind
    comparing: StrictBool = False
    groups: list[Key] = Field(default_factory=list, max_length=16)
    preferred_methods: list[Key] = Field(default_factory=list, max_length=16)
    allow_auto_axis: StrictBool = True
    max_plan_nodes: StrictInt = Field(default=64, ge=1, le=512)
    max_query_cost: StrictInt = Field(default=32, ge=1, le=256)

    @model_validator(mode="after")
    def unique_lists(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("AnalysisGoal.groups 不得重复。")
        if len(set(self.preferred_methods)) != len(self.preferred_methods):
            raise ValueError("AnalysisGoal.preferred_methods 不得重复。")
        if self.goal in ("compare", "locate_drivers", "formula_decompose", "multi_dim_discover") and not self.comparing:
            raise ValueError(f"分析目标 {self.goal} 必须开启 comparing=True。")
        return self


class MethodSpec(Contract):
    """Declarative registry entry describing one mathematical/attribution method."""

    method_id: Key
    operation: Operation
    answers_goals: list[AnalysisGoalKind] = Field(min_length=1, max_length=8)
    required_proofs: list[str] = Field(min_length=1, max_length=16)
    estimated_cost: StrictInt = Field(ge=0, le=1000)
    non_causal_limit: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_entries(self) -> Self:
        if len(set(self.answers_goals)) != len(self.answers_goals):
            raise ValueError("MethodSpec.answers_goals 不得重复。")
        if len(set(self.required_proofs)) != len(self.required_proofs):
            raise ValueError("MethodSpec.required_proofs 不得重复。")
        return self


class MethodRejection(Contract):
    """Explicit disclosure explaining why a candidate method was disqualified."""

    method_id: Key
    operation: Operation
    code: Key
    reason: str = Field(min_length=1, max_length=300)


class ObservationReuseRef(Contract):
    """Same-version, same-domain observation reused by the planner without re-reading."""

    observation_id: str = Field(min_length=1, max_length=128)
    release_fingerprint: str = Field(min_length=16, max_length=128)
    side: Literal["target", "reference"]
    period: Period
    as_of: datetime | None = None
    groups: list[Key] = Field(default_factory=list, max_length=16)
    source_pins_digest: str = Field(min_length=16, max_length=128)
    actor_domain: str = Field(min_length=1, max_length=256)

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_as_of(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "as_of")

    @model_validator(mode="after")
    def unique_groups(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("ObservationReuseRef.groups 不得重复。")
        return self


class PlannedMethodStep(Contract):
    """One selected method step inside a bounded TAE plan."""

    step_id: Key
    method_id: Key
    operation: Operation
    required: StrictBool = True
    sides: list[Literal["target", "reference"]] = Field(min_length=1, max_length=2)
    groups: list[Key] = Field(default_factory=list, max_length=16)
    estimated_cost: StrictInt = Field(ge=0, le=1000)
    reused_observations: list[ObservationReuseRef] = Field(default_factory=list, max_length=4)
    required_proofs: list[str] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len(set(self.sides)) != len(self.sides):
            raise ValueError("PlannedMethodStep.sides 不得重复。")
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("PlannedMethodStep.groups 不得重复。")
        return self


class AnalysisPlanV3(Contract):
    """Deterministic output of the Phase 3 goal-driven TAE bounded planner bound to exact coordinates."""

    plan_id: str = Field(min_length=16, max_length=128)
    edition: Literal["tae.graph/3.0.0"] = EDITION_V3
    goal: AnalysisGoal
    release_fingerprint: str = Field(min_length=16, max_length=128)
    actor_domain: str = Field(min_length=1, max_length=256)
    source_pins_digest: str = Field(min_length=16, max_length=128)
    period: Period
    reference_period: Period | None = None
    as_of: datetime | None = None
    selected_steps: list[PlannedMethodStep] = Field(default_factory=list, max_length=64)
    rejected_methods: list[MethodRejection] = Field(default_factory=list, max_length=64)
    pruned_dominated: list[Key] = Field(default_factory=list, max_length=64)
    unexplored_branches: list[str] = Field(default_factory=list, max_length=64)
    explored_nodes: StrictInt = Field(default=0, ge=0)
    explored_cost: StrictInt = Field(default=0, ge=0)
    complete: StrictBool = True

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_as_of(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "as_of")

    @model_validator(mode="after")
    def validate_plan_bounds(self) -> Self:
        if self.goal.comparing and self.reference_period is None:
            raise ValueError("comparing=True 的分析计划必须绑定 reference_period。")
        if not self.goal.comparing and self.reference_period is not None:
            raise ValueError("comparing=False 的分析计划不得携带 reference_period。")
        if any(not branch.strip() for branch in self.unexplored_branches):
            raise ValueError("unexplored_branches 不得包含空白分支说明。")

        plan_as_of_utc = self.as_of.astimezone(UTC) if self.as_of is not None else None
        seen_steps: set[str] = set()
        seen_obs_coords: dict[str, tuple[Any, ...]] = {}
        total_cost = 0
        for step in self.selected_steps:
            if step.step_id in seen_steps:
                raise ValueError(f"AnalysisPlanV3 包含重复 step_id {step.step_id}。")
            seen_steps.add(step.step_id)
            if not self.goal.comparing and "reference" in step.sides:
                raise ValueError("非比较计划不得包含 reference 端点步骤。")
            total_cost += step.estimated_cost
            seen_obs_sides: set[str] = set()
            for obs in step.reused_observations:
                if obs.release_fingerprint != self.release_fingerprint:
                    raise ValueError("禁止跨发布版本借用历史观测作为同版复用证明。")
                if obs.actor_domain != self.actor_domain:
                    raise ValueError("禁止跨主体授权域复用观测证明。")
                if obs.source_pins_digest != self.source_pins_digest:
                    raise ValueError("禁止跨来源快照复用观测证明。")
                if obs.side not in step.sides:
                    raise ValueError(f"步骤 {step.step_id} 复用了不在 step.sides 中的端点 {obs.side}。")
                if obs.side in seen_obs_sides:
                    raise ValueError(f"步骤 {step.step_id} 对同一端点 {obs.side} 重复声明复用观测。")
                seen_obs_sides.add(obs.side)
                if obs.groups != step.groups:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的分组维度与步骤不一致。")
                expected_period = self.reference_period if obs.side == "reference" else self.period
                if obs.period != expected_period:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的业务期间与端点期间不一致。")
                obs_as_of_utc = obs.as_of.astimezone(UTC) if obs.as_of is not None else None
                if obs_as_of_utc != plan_as_of_utc:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的 as_of 时点与计划不一致。")
                coords = (obs.release_fingerprint, obs.actor_domain, obs.source_pins_digest, obs.side,
                          obs.period.wire(), obs_as_of_utc, tuple(obs.groups))
                if obs.observation_id in seen_obs_coords and seen_obs_coords[obs.observation_id] != coords:
                    raise ValueError(f"观测标识 {obs.observation_id} 在计划中绑定了相互冲突的坐标。")
                seen_obs_coords[obs.observation_id] = coords

        min_nodes = len(self.selected_steps) + len(self.pruned_dominated)
        if self.explored_nodes < min_nodes:
            raise ValueError("explored_nodes 不得小于已选步骤与剪枝支配方案数之和。")
        if self.explored_cost < total_cost:
            raise ValueError("explored_cost 不得小于 selected_steps 预计代价之和。")
        if self.explored_nodes > self.goal.max_plan_nodes:
            raise ValueError("规划节点数超过 max_plan_nodes 规划上限。")
        if self.explored_cost > self.goal.max_query_cost:
            raise ValueError("规划代价之和超过 max_query_cost 预算上限。")
        if self.unexplored_branches and self.complete:
            raise ValueError("存在未探索分支 unexplored_branches 时，complete 必须为 False。")
        if not self.complete and not self.unexplored_branches:
            raise ValueError("complete=False 时必须列出未探索分支 unexplored_branches。")
        return self


class AxisCandidate(Contract):
    """One authorized, deduplicated analytical role axis discovered from a graph."""

    term_id: Key
    label: Label
    origin: Literal["direct_fact", "static_relation", "temporal_relation"]
    identity_signature: str = Field(min_length=1, max_length=256)
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = "fact_day"
    fact_coverage: list[Key] = Field(min_length=1, max_length=32)
    eligible: StrictBool = True

    @model_validator(mode="after")
    def unique_facts(self) -> Self:
        if len(set(self.fact_coverage)) != len(self.fact_coverage):
            raise ValueError("AxisCandidate.fact_coverage 不得重复。")
        return self


class AxisRejection(Contract):
    """Explicit disclosure for an excluded candidate dimension axis."""

    term_id: Key
    code: Key
    reason: str = Field(min_length=1, max_length=300)


class AxisDiscoveryResult(Contract):
    """Deterministic common-axis discovery result across facts and composite metrics."""

    required_facts: list[Key] = Field(default_factory=list, max_length=64)
    common_axes: list[AxisCandidate] = Field(default_factory=list, max_length=64)
    rejected_axes: list[AxisRejection] = Field(default_factory=list, max_length=128)
    selected_axis: Key | None = None
    criterion: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def validate_axes(self) -> Self:
        if len(set(self.required_facts)) != len(self.required_facts):
            raise ValueError("required_facts 不得重复。")
        term_ids: set[str] = set()
        signatures: set[str] = set()
        shared_coverage: set[str] | None = set(self.required_facts) if self.required_facts else None
        for axis in self.common_axes:
            if not axis.eligible:
                raise ValueError(f"common_axes 中的轴 {axis.term_id} 必须为 eligible=True。")
            if axis.term_id in term_ids:
                raise ValueError(f"common_axes 存在重复词条 {axis.term_id}。")
            if axis.identity_signature in signatures:
                raise ValueError(f"common_axes 存在未去重的等价身份签名 {axis.identity_signature}。")
            cov = set(axis.fact_coverage)
            if self.required_facts and not set(self.required_facts) <= cov:
                raise ValueError(f"公共轴 {axis.term_id} 未覆盖全部必需事实 {self.required_facts}。")
            if shared_coverage is None:
                shared_coverage = cov
            elif not self.required_facts and cov != shared_coverage:
                raise ValueError(f"common_axes 中的轴 {axis.term_id} 事实覆盖域与其他公共轴不一致。")
            term_ids.add(axis.term_id)
            signatures.add(axis.identity_signature)
        for rej in self.rejected_axes:
            if rej.term_id in term_ids:
                raise ValueError(f"维度 {rej.term_id} 不得同时出现在 common_axes 与 rejected_axes。")
        if self.selected_axis is not None and self.selected_axis not in term_ids:
            raise ValueError(f"selected_axis {self.selected_axis} 必须属于 common_axes。")
        return self


class CertifiedJointCell(Contract):
    """One certified joint cell preserving meaningful member whitespace (`LiteralStr`)."""

    members: list[LiteralStr] = Field(min_length=2, max_length=16)
    support: list[StrictInt] = Field(min_length=2, max_length=2)
    net: str

    @model_validator(mode="after")
    def validate_cell(self) -> Self:
        if any(s < 0 for s in self.support):
            raise ValueError("CertifiedJointCell.support 必须为非负整数。")
        net_val = _safe_number(self.net, "CertifiedJointCell.net")
        if max(self.support) == 0 and net_val != 0:
            raise ValueError("双侧样本量均为 0 的联合格不得携带非零贡献值。")
        return self


class MultiDimCoverage(Contract):
    """Typed global-basis coverage & overlap accounting for multi-dim search candidates."""

    basis: Literal["global"] = "global"
    covered: list[StrictInt] = Field(min_length=1, max_length=50000)
    union: str
    uncovered: str
    unit: str = Field(default="", max_length=40)

    @model_validator(mode="after")
    def validate_cov(self) -> Self:
        if len(set(self.covered)) != len(self.covered) or any(c < 0 for c in self.covered):
            raise ValueError("MultiDimCoverage.covered 必须为无重复的非负整数索引。")
        if self.covered != sorted(self.covered):
            raise ValueError("MultiDimCoverage.covered 必须按升序规范排列。")
        _safe_number(self.union, "MultiDimCoverage.union")
        _safe_number(self.uncovered, "MultiDimCoverage.uncovered")
        return self


class MultiDimCandidate(Contract):
    """One ranked multi-dimensional slice with exact safe absolute-contribution upper bound."""

    candidate_id: str = Field(min_length=16, max_length=128)
    predicate: dict[Key, LiteralStr] = Field(min_length=1, max_length=16)
    labels: list[LiteralStr] = Field(min_length=1, max_length=16)
    cells: list[StrictInt] = Field(min_length=1, max_length=50000)
    support: list[StrictInt] = Field(min_length=2, max_length=2)
    global_net: str
    abs_upper_bound: str
    cancellation_ratio: str = "0"
    rank: StrictInt = Field(ge=1)
    reserved_for_cancellation: StrictBool = False
    local: Json | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> Self:
        if len(self.labels) != len(self.predicate):
            raise ValueError("MultiDimCandidate.labels 长度必须与 predicate 键数一致。")
        if len(set(self.cells)) != len(self.cells) or any(c < 0 for c in self.cells):
            raise ValueError("MultiDimCandidate.cells 必须为无重复的非负整数索引。")
        if any(s < 0 for s in self.support):
            raise ValueError("MultiDimCandidate.support 必须为非负整数。")
        net = _safe_number(self.global_net, "MultiDimCandidate.global_net")
        bound = _safe_number(self.abs_upper_bound, "MultiDimCandidate.abs_upper_bound")
        ratio = _safe_number(self.cancellation_ratio, "MultiDimCandidate.cancellation_ratio")
        if bound < abs(net):
            raise ValueError("安全绝对贡献上界 abs_upper_bound 不得小于 |global_net|。")
        if len(self.cells) == 1:
            if bound != abs(net) or ratio != 0 or self.reserved_for_cancellation:
                raise ValueError("单格切片不可能发生子格正负抵消，abs_upper_bound 须等于 |global_net| 且不可标记抵消保留。")
        expected_ratio = (bound - abs(net)) / bound if bound > 0 else Fraction(0)
        if ratio < 0 or ratio > 1 or ratio != expected_ratio:
            raise ValueError("cancellation_ratio 必须严格等于 (abs_upper_bound - |global_net|) / abs_upper_bound。")
        return self


class MultiDimSearchResult(Contract):
    """Honest bounded multi-dim search result cryptographically reconciled against certified joint cells."""

    method: Literal["joint.bounded_abs/2"] = "joint.bounded_abs/2"
    groups: list[Key] = Field(min_length=2, max_length=16)
    unit: str = Field(default="", max_length=40)
    certified_cells: list[CertifiedJointCell] = Field(default_factory=list, max_length=50000)
    total_cells: StrictInt = Field(default=0, ge=0)
    candidates: list[MultiDimCandidate] = Field(default_factory=list, max_length=500)
    searched_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    unvisited_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    marginal_cancellation_reserved: StrictInt = Field(default=0, ge=0)
    visited: StrictInt = Field(default=0, ge=0)
    unsupported: StrictInt = Field(default=0, ge=0)
    eligible: StrictInt = Field(default=0, ge=0)
    cutoff_ties: StrictInt = Field(default=0, ge=0)
    complete: StrictBool = True
    scope_disclosure: str = Field(min_length=1, max_length=300)
    search_scope: Literal["global"] = "global"
    additive: Literal[False] = False
    coverage: MultiDimCoverage | None = None

    @model_validator(mode="after")
    def validate_search_honesty(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("MultiDimSearchResult.groups 不得重复。")
        if self.total_cells != len(self.certified_cells):
            raise ValueError("total_cells 必须严格等于 certified_cells 长度。")

        group_idx = {g: i for i, g in enumerate(self.groups)}
        seen_members: set[tuple[str, ...]] = set()
        cell_nets: list[Fraction] = []
        for cell in self.certified_cells:
            if len(cell.members) != len(self.groups):
                raise ValueError("CertifiedJointCell.members 长度必须与 groups 一致。")
            mkey = tuple(cell.members)
            if mkey in seen_members:
                raise ValueError(f"certified_cells 存在重复的完整联合键 {mkey}。")
            seen_members.add(mkey)
            cell_nets.append(_safe_number(cell.net, "cell.net"))
        total_delta = _safe_number(sum(cell_nets, Fraction()), "total_delta")

        group_set = set(self.groups)
        searched_set: set[tuple[str, ...]] = set()
        for axes in self.searched_axes:
            if not axes or len(set(axes)) != len(axes) or not set(axes) <= group_set:
                raise ValueError("searched_axes 必须引用合法且不重复的 groups 维度。")
            sig = tuple(sorted(axes))
            if sig in searched_set:
                raise ValueError(f"searched_axes 包含重复轴组合 {axes}。")
            searched_set.add(sig)
        unvisited_set: set[tuple[str, ...]] = set()
        for axes in self.unvisited_axes:
            if not axes or len(set(axes)) != len(axes) or not set(axes) <= group_set:
                raise ValueError("unvisited_axes 必须引用合法且不重复的 groups 维度。")
            sig = tuple(sorted(axes))
            if sig in unvisited_set or sig in searched_set:
                raise ValueError(f"unvisited_axes 存在重复或与 searched_axes 重叠的轴组合 {axes}。")
            unvisited_set.add(sig)

        total_searched_buckets = 0
        for axes in self.searched_axes:
            idxs = [group_idx[a] for a in axes]
            buckets = {tuple(cell.members[i] for i in idxs) for cell in self.certified_cells}
            total_searched_buckets += len(buckets)

        if self.visited > total_searched_buckets:
            raise ValueError(
                f"visited（{self.visited}）不得大于已搜索轴组合的桶总数（{total_searched_buckets}）。"
            )
        if self.visited < self.unsupported + self.eligible:
            raise ValueError("visited 必须大于等于 unsupported + eligible。")
        if len(self.candidates) > self.eligible:
            raise ValueError("返回候选数 candidates 不得超过 eligible。")
        if self.cutoff_ties > max(0, self.eligible - len(self.candidates)):
            raise ValueError("cutoff_ties 不得超过被截断的合格候选数。")
        reserved_in_out = sum(1 for c in self.candidates if c.reserved_for_cancellation)
        if self.marginal_cancellation_reserved < reserved_in_out or self.marginal_cancellation_reserved > self.visited:
            raise ValueError("marginal_cancellation_reserved 计数与候选及已访问桶数不一致。")

        if self.unvisited_axes and self.complete:
            raise ValueError("存在未访问轴组合 unvisited_axes 时，complete 必须为 False。")
        if self.complete:
            if not self.searched_axes:
                raise ValueError("complete=True 时必须至少记录一个已搜索轴组合 searched_axes。")
            if self.visited != total_searched_buckets:
                raise ValueError(
                    f"complete=True 时 visited（{self.visited}）必须精确等于已搜索轴组合的桶总数（{total_searched_buckets}）。"
                )
        else:
            if "已检查范围内" not in self.scope_disclosure:
                raise ValueError("未穷尽搜索时，scope_disclosure 必须明确标注“已检查范围内”。")
            if not self.unvisited_axes and self.visited >= total_searched_buckets:
                raise ValueError("complete=False 时必须存在未访问轴组合或已访问桶数少于轴组合桶总数。")

        all_covered: set[int] = set()
        seen_cids: set[str] = set()
        seen_preds: set[tuple[tuple[str, str], ...]] = set()
        for cand in self.candidates:
            if cand.candidate_id in seen_cids:
                raise ValueError(f"存在重复 candidate_id {cand.candidate_id}。")
            seen_cids.add(cand.candidate_id)
            pred_key = tuple(sorted(cand.predicate.items()))
            if pred_key in seen_preds:
                raise ValueError(f"存在重复候选谓词切片 {cand.predicate}。")
            seen_preds.add(pred_key)
            if cand.rank > self.eligible:
                raise ValueError(f"候选切片 {cand.candidate_id} 的 rank（{cand.rank}）不得大于 eligible（{self.eligible}）。")
            sig = tuple(sorted(cand.predicate.keys()))
            if sig not in searched_set:
                raise ValueError(f"候选切片 {cand.candidate_id} 的维度组合不在 searched_axes 中。")
            matching = [
                i for i, cell in enumerate(self.certified_cells)
                if all(cell.members[group_idx[k]] == v for k, v in cand.predicate.items())
            ]
            if sorted(cand.cells) != matching:
                raise ValueError(f"候选切片 {cand.candidate_id} 的 cells 与 certified_cells 精确匹配集不一致。")
            exp_net = _safe_number(sum((cell_nets[i] for i in matching), Fraction()), "exp_net")
            exp_bound = _safe_number(sum((abs(cell_nets[i]) for i in matching), Fraction()), "exp_bound")
            exp_sup = [
                sum(self.certified_cells[i].support[0] for i in matching),
                sum(self.certified_cells[i].support[1] for i in matching),
            ]
            if exact(_safe_number(cand.global_net, "cand.global_net")) != exact(exp_net):
                raise ValueError(f"候选切片 {cand.candidate_id} 的 global_net 与联合格精确求和不一致。")
            if exact(_safe_number(cand.abs_upper_bound, "cand.abs_upper_bound")) != exact(exp_bound):
                raise ValueError(f"候选切片 {cand.candidate_id} 的 abs_upper_bound 与联合格绝对贡献之和不一致。")
            if cand.support != exp_sup:
                raise ValueError(f"候选切片 {cand.candidate_id} 的 support 与联合格样本量之和不一致。")
            all_covered.update(matching)

        if self.candidates:
            if self.coverage is None:
                raise ValueError("存在候选切片时必须提供 MultiDimCoverage 全局覆盖核算。")
            if self.coverage.unit != self.unit:
                raise ValueError(f"coverage.unit（{self.coverage.unit!r}）与搜索单位（{self.unit!r}）不一致。")
            sorted_cov = sorted(all_covered)
            if self.coverage.covered != sorted_cov:
                raise ValueError("coverage.covered 必须严格等于所有返回候选切片的联合格并集。")
            exp_union = _safe_number(sum((cell_nets[i] for i in sorted_cov), Fraction()), "exp_union")
            exp_uncovered = _safe_number(total_delta - exp_union, "exp_uncovered")
            if exact(_safe_number(self.coverage.union, "coverage.union")) != exact(exp_union):
                raise ValueError("coverage.union 与已覆盖联合格精确求和不一致。")
            if exact(_safe_number(self.coverage.uncovered, "coverage.uncovered")) != exact(exp_uncovered):
                raise ValueError("coverage.uncovered 与总差减已覆盖并集不一致。")
        elif self.coverage is not None:
            raise ValueError("无返回候选切片时不得伪造 coverage 覆盖核算。")
        return self


@runtime_checkable
class MetricDagResolver(Protocol):
    """TSM 3.0 pinned cross-metric DAG compiler & linked player group analyzer."""

    def resolve_dag(
        self,
        parent: ReleaseWrapperV2,
        releases: dict[Member, ReleaseWrapperV2],
        *,
        release_manifests: dict[Member, Json] | None = None,
    ) -> MetricDagBundle:
        ...


@runtime_checkable
class GoalMethodPlanner(Protocol):
    """TAE 3.0 declarative method registry & bounded goal-driven planner."""

    def list_methods(self) -> list[MethodSpec]:
        ...

    def plan_analysis(
        self,
        graph: DefinitionGraph,
        goal: AnalysisGoal,
        *,
        release_fingerprint: str,
        actor_domain: str,
        source_pins_digest: str,
        period: Period,
        reference_period: Period | None = None,
        as_of: datetime | None = None,
        existing_observations: list[ObservationReuseRef] | None = None,
        disabled: tuple[str, ...] = (),
        bundle: MetricDagBundle | None = None,
    ) -> AnalysisPlanV3:
        ...


@runtime_checkable
class AxisDiscoverer(Protocol):
    """TAE 3.0 automatic authorized role-axis discovery protocol."""

    def discover_axes(
        self, graph: DefinitionGraph, *, bundle: MetricDagBundle | None = None
    ) -> AxisDiscoveryResult:
        ...


__all__ = [
    "EDITION_V3",
    "AnalysisGoal",
    "AnalysisGoalKind",
    "AnalysisPlanV3",
    "AxisCandidate",
    "AxisDiscoverer",
    "AxisDiscoveryResult",
    "AxisRejection",
    "CertifiedJointCell",
    "CommonWatermarkClosure",
    "CompositeExecutionResultV3",
    "GoalMethodPlanner",
    "LinkedPlayerGroup",
    "MethodRejection",
    "MethodSpec",
    "MetricDagBundle",
    "MetricDagResolver",
    "MetricDependencyPin",
    "MultiDimCandidate",
    "MultiDimCoverage",
    "MultiDimSearchResult",
    "ObservationReuseRef",
    "PlannedMethodStep",
    "local_fact_subgraph",
]
