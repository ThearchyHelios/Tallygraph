"""Tier-3 Phase 5 Frozen Contracts: Unified Cutover, Multi-Tenant Platform, Semantic Exchange & Blind Acceptance.

Strictly acyclic layering: imports ONLY `..contracts` (no `tally.tsm`, `tally.tse`, `tally.tae`,
`tally.host`, `app.db`, or `app.api`). Keep validation lightweight, explicit-seal, and fail-closed
with zero combinatorial solvers.
"""
from __future__ import annotations

import math
import posixpath
import re
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal, Protocol, Self, runtime_checkable

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from ..contracts import Contract, Json, Key, Label, Member, digest

PLATFORM_EDITION_V5 = "tally.platform/5.0.0"

# Length-bounded scalar aliases aligned 1-to-1 with models_tally_v5.py SQL column widths
# (portable across SQLite 3.49.1, PostgreSQL 18.6, and MySQL 8.0.46).
RefId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
ActorId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
IdemKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
FormatVersion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
RelPath = Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, max_length=256)]


class _P5Contract(Contract):
    """Always revalidate nested typed instances so model_construct or mutated objects cannot bypass seals."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, revalidate_instances="always")


CutoverSurface = Literal[
    "chat_attribution",
    "canvas_workflow",
    "monitoring_watch",
    "weekly_report",
    "gateway_mcp_a2a",
    "harness_diagnostics",
]
CutoverPurpose = Literal[
    "query",
    "compare",
    "attribution",
    "investigation",
    "workflow",
    "monitor",
    "report",
    "gateway",
]
WriterAuthority = Literal["legacy", "tsm2"]
FallbackRefusalCode = Literal[
    "cutover_active",
    "unmapped_filter_dropped",
    "unauthorized_cutover_object",
    "release_unavailable",
    "tenant_mismatch",
]
QuotaLimitCode = Literal[
    "max_concurrent_jobs",
    "max_daily_queries",
    "max_rows_per_query",
    "max_model_calls_per_day",
    "source_not_allowed",
    "actor_not_allowed",
    "cross_tenant_denied",
]
PlatformJobKind = Literal[
    "learning",
    "query",
    "analysis",
    "investigation",
    "exchange",
    "blind_acceptance",
]
PlatformJobState = Literal["queued", "running", "succeeded", "failed", "cancelled"]
AuditCategory = Literal["cutover", "quota", "job", "exchange", "blind_acceptance", "access_denied"]
AuditOutcome = Literal["allowed", "refused", "succeeded", "failed", "cancelled"]
ExchangeFormat = Literal["dbt_metricflow_v1", "wren_mdl_v1"]
ExchangeEquivalence = Literal["full_equivalent", "scoped_equivalent", "roundtrip_only", "unsupported"]
LossSeverity = Literal["info", "scoped", "blocking"]
OperationCode = Literal["C01", "C02", "C03", "C04", "C05", "C06", "C07", "C08", "C09", "C10"]
DatabaseDialect = Literal["sqlite", "postgresql", "mysql"]
BlindStageKind = Literal[
    "learn",
    "query_compare",
    "multidim_discover",
    "investigate_redirect",
    "amend_restate",
    "cutover_parity",
    "exchange_roundtrip",
]

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _to_utc(dt: datetime, field_name: str) -> datetime:
    if dt.utcoffset() is None:
        raise ValueError(f"{field_name} 必须携带显式时区偏移。")
    try:
        return dt.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError(f"{field_name} 转换 UTC 时发生时间溢出。") from exc


def _require_sha256(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{field_name} 必须为 64 位小写十六进制 SHA-256 摘要。")


def _require_unique(items: list[Any], field_name: str) -> None:
    if len(items) != len(set(items)):
        raise ValueError(f"{field_name} 不允许包含重复项。")


def _require_canonical_relpath(path: str, field_name: str) -> None:
    """Reject non-canonical, dot-segment, empty/whitespace-only, control-char, or root-escaped paths."""
    if (
        not path
        or path != path.strip()
        or "\\" in path
        or path.startswith("/")
        or path.endswith("/")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
    ):
        raise ValueError(f"{field_name} 必须为规范化的相对 POSIX 路径。")
    segments = path.split("/")
    if any(seg in ("", ".", "..") or not seg.strip() for seg in segments):
        raise ValueError(f"{field_name} 不允许包含空段、空白段、'.' 或 '..' 路径段。")
    if posixpath.normpath(path) != path or path == ".":
        raise ValueError(f"{field_name} 必须为规范化路径。")


def _validate_json_value(value: Any, field_name: str, *, depth: int = 0) -> None:
    if depth > 16:
        raise ValueError(f"{field_name} 嵌套层级过深。")
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} 不允许包含 NaN 或无穷大数值。")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item, field_name, depth=depth + 1)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"{field_name} 字典键必须为字符串。")
            _validate_json_value(v, field_name, depth=depth + 1)
        return
    raise ValueError(f"{field_name} 必须为合法 JSON 值。")


_UNSEALED_CACHE: dict[type[Contract], type[Contract]] = {}


def _seal_model(cls: type[Contract], tag: str, digest_field: str, raw: dict[str, Any]) -> Any:
    """Validate fields (including nested typed models), compute canonical wire digest, and re-validate."""
    unsealed = _UNSEALED_CACHE.get(cls)
    if unsealed is None:
        class _Unsealed(cls):  # type: ignore[valid-type,misc]
            @model_validator(mode="after")
            def _validate(self) -> Self:  # type: ignore[override]
                return self

        _UNSEALED_CACHE[cls] = unsealed = _Unsealed
    probe = unsealed.model_validate({**raw, digest_field: "0" * 64})
    wire = probe.wire()
    wire.pop(digest_field, None)
    computed = digest([tag, wire])
    return cls.model_validate({**wire, digest_field: computed})


# ---------------------------------------------------------------------------
# 1. Unified Entry Cutover & Single-Writer Routing (R-P5-1)
# ---------------------------------------------------------------------------

def compute_cutover_entry_digest(entry: CutoverRegistryEntry | dict[str, Any]) -> str:
    data = entry.wire() if isinstance(entry, CutoverRegistryEntry) else dict(entry)
    payload = {k: v for k, v in data.items() if k != "entry_digest"}
    return digest(["tally.cutover_entry/5.0.0", payload])


class CutoverRegistryEntry(_P5Contract):
    """Single formal writer assignment for one (tenant, space, object, purpose)."""
    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    entry_id: Key
    tenant_id: Key
    space_id: Key
    object_id: Key
    purpose: CutoverPurpose
    writer_authority: WriterAuthority
    release_id: RefId | None = None
    revision: StrictInt = Field(default=1, ge=1)
    enabled_surfaces: list[CutoverSurface] = Field(min_length=1, max_length=6)
    forbid_silent_fallback: StrictBool = True
    rollback_routing_only: StrictBool = True
    previous_authority: WriterAuthority | None = None
    updated_at: AwareDatetime
    updated_by: ActorId
    entry_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _to_utc(self.updated_at, "updated_at")
        _require_unique(self.enabled_surfaces, "enabled_surfaces")
        if not self.rollback_routing_only:
            raise ValueError("rollback_routing_only 必须始终为 True，回退只能改路由，不能改写历史原件。")
        if self.writer_authority == "tsm2":
            if not self.release_id:
                raise ValueError("writer_authority='tsm2' 时必须绑定明确的 release_id。")
            if not self.forbid_silent_fallback:
                raise ValueError("writer_authority='tsm2' 时禁止静默回退到旧路径。")
        if self.revision == 1 and self.previous_authority is not None:
            raise ValueError("首个修订不应声明 previous_authority。")
        if self.revision > 1 and self.previous_authority is None:
            raise ValueError("变更后的切换修订必须记录 previous_authority。")
        _require_sha256(self.entry_digest, "entry_digest")
        if self.entry_digest != compute_cutover_entry_digest(self):
            raise ValueError("entry_digest 与切换登记内容不匹配。")
        return self


def seal_cutover_entry(**kwargs: Any) -> CutoverRegistryEntry:
    raw = {k: v for k, v in kwargs.items() if k != "entry_digest"}
    raw["edition"] = PLATFORM_EDITION_V5
    return _seal_model(CutoverRegistryEntry, "tally.cutover_entry/5.0.0", "entry_digest", raw)


class LegacyFallbackRefusal(_P5Contract):
    """Explicit fail-closed refusal when a cutover-active or unmapped request cannot fall back."""
    code: FallbackRefusalCode
    surface: CutoverSurface
    space_id: Key
    object_id: Key
    purpose: CutoverPurpose
    reason: Label
    unmapped_filters: list[Key] = Field(default_factory=list, max_length=32)
    fallback_blocked: StrictBool = True

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_unique(self.unmapped_filters, "unmapped_filters")
        if not self.fallback_blocked:
            raise ValueError("fallback_blocked 必须始终为 True。")
        if self.code == "unmapped_filter_dropped" and not self.unmapped_filters:
            raise ValueError("unmapped_filter_dropped 必须列出被拒收的未映射筛选键。")
        return self


def compute_cutover_decision_digest(decision: CutoverRouteDecision | dict[str, Any]) -> str:
    data = decision.wire() if isinstance(decision, CutoverRouteDecision) else dict(decision)
    payload = {k: v for k, v in data.items() if k != "decision_digest"}
    return digest(["tally.cutover_decision/5.0.0", payload])


class CutoverRouteDecision(_P5Contract):
    """Auditable routing verdict returned by CutoverRouter for any unified entry surface."""
    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    decision_id: Key
    surface: CutoverSurface
    tenant_id: Key
    space_id: Key
    object_id: Key
    purpose: CutoverPurpose
    resolved_authority: WriterAuthority
    release_id: RefId | None = None
    registry_revision: StrictInt = Field(ge=0)
    allowed: StrictBool
    fallback_blocked: StrictBool = True
    refusal: LegacyFallbackRefusal | None = None
    decided_at: AwareDatetime
    decision_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _to_utc(self.decided_at, "decided_at")
        if not self.fallback_blocked:
            raise ValueError("fallback_blocked 必须始终为 True。")
        if self.allowed:
            if self.refusal is not None:
                raise ValueError("allowed=True 时不得附带 refusal。")
            if self.resolved_authority == "tsm2":
                if not self.release_id or self.registry_revision < 1:
                    raise ValueError("TSM 2.0 放行路由必须绑定 release_id 且 registry_revision >= 1。")
        else:
            if self.refusal is None:
                raise ValueError("allowed=False 时必须提供明确的 refusal。")
            if (
                self.refusal.surface != self.surface
                or self.refusal.space_id != self.space_id
                or self.refusal.object_id != self.object_id
                or self.refusal.purpose != self.purpose
            ):
                raise ValueError("refusal 的入口、空间、对象与用途必须与路由决策一致。")
        _require_sha256(self.decision_digest, "decision_digest")
        if self.decision_digest != compute_cutover_decision_digest(self):
            raise ValueError("decision_digest 与路由决策内容不匹配。")
        return self


def seal_cutover_decision(**kwargs: Any) -> CutoverRouteDecision:
    raw = {k: v for k, v in kwargs.items() if k != "decision_digest"}
    raw["edition"] = PLATFORM_EDITION_V5
    return _seal_model(CutoverRouteDecision, "tally.cutover_decision/5.0.0", "decision_digest", raw)


# ---------------------------------------------------------------------------
# 2. Multi-Tenant Isolation, Quotas, Idempotent Jobs & Audit Telemetry (R-P5-2)
# ---------------------------------------------------------------------------

def compute_tenant_policy_digest(policy: TenantWorkspacePolicy | dict[str, Any]) -> str:
    data = policy.wire() if isinstance(policy, TenantWorkspacePolicy) else dict(policy)
    payload = {k: v for k, v in data.items() if k != "policy_digest"}
    return digest(["tally.tenant_policy/5.0.0", payload])


class TenantWorkspacePolicy(_P5Contract):
    """Strict tenant and workspace isolation boundary plus hard operational quotas."""
    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    tenant_id: Key
    space_id: Key
    allowed_source_ids: list[RefId] = Field(default_factory=list, max_length=64)
    allowed_actor_ids: list[ActorId] = Field(default_factory=list, max_length=256)
    max_concurrent_jobs: StrictInt = Field(default=4, ge=1, le=64)
    max_daily_queries: StrictInt = Field(default=200, ge=1, le=100_000)
    max_rows_per_query: StrictInt = Field(default=50_000, ge=1, le=1_000_000)
    max_model_calls_per_day: StrictInt = Field(default=100, ge=0, le=50_000)
    allow_cross_tenant_read: StrictBool = False
    allow_cross_tenant_template_share: StrictBool = False
    revision: StrictInt = Field(default=1, ge=1)
    policy_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_unique(self.allowed_source_ids, "allowed_source_ids")
        _require_unique(self.allowed_actor_ids, "allowed_actor_ids")
        if self.allow_cross_tenant_read:
            raise ValueError("allow_cross_tenant_read 必须始终为 False，禁止跨租户读取。")
        if self.allow_cross_tenant_template_share:
            raise ValueError("allow_cross_tenant_template_share 必须始终为 False，禁止跨租户共享模板。")
        _require_sha256(self.policy_digest, "policy_digest")
        if self.policy_digest != compute_tenant_policy_digest(self):
            raise ValueError("policy_digest 与租户策略内容不匹配。")
        return self


def seal_tenant_policy(**kwargs: Any) -> TenantWorkspacePolicy:
    raw = {k: v for k, v in kwargs.items() if k != "policy_digest"}
    raw["edition"] = PLATFORM_EDITION_V5
    return _seal_model(TenantWorkspacePolicy, "tally.tenant_policy/5.0.0", "policy_digest", raw)


class TenantQuotaUsage(_P5Contract):
    """Point-in-time quota usage snapshot for one tenant workspace on a UTC day."""
    tenant_id: Key
    space_id: Key
    day_utc: str
    active_jobs: StrictInt = Field(ge=0)
    daily_queries_used: StrictInt = Field(ge=0)
    daily_model_calls_used: StrictInt = Field(ge=0)
    requested_rows: StrictInt = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if not _DAY_RE.fullmatch(self.day_utc):
            raise ValueError("day_utc 必须为 YYYY-MM-DD 格式。")
        try:
            date.fromisoformat(self.day_utc)
        except ValueError as exc:
            raise ValueError("day_utc 不是合法的公历日期。") from exc
        return self


class TenantQuotaDecision(_P5Contract):
    """Fail-closed admission result against TenantWorkspacePolicy."""
    tenant_id: Key
    space_id: Key
    allowed: StrictBool
    violated_limits: list[QuotaLimitCode] = Field(default_factory=list, max_length=7)
    policy_digest: str
    usage: TenantQuotaUsage

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_sha256(self.policy_digest, "policy_digest")
        _require_unique(self.violated_limits, "violated_limits")
        if self.usage.tenant_id != self.tenant_id or self.usage.space_id != self.space_id:
            raise ValueError("usage 归属租户或空间与配额判定不一致。")
        if self.allowed and self.violated_limits:
            raise ValueError("allowed=True 时 violated_limits 必须为空。")
        if not self.allowed and not self.violated_limits:
            raise ValueError("allowed=False 时必须列出至少一项触发的限制。")
        return self


def compute_job_receipt_digest(receipt: IdempotentJobReceipt | dict[str, Any]) -> str:
    data = receipt.wire() if isinstance(receipt, IdempotentJobReceipt) else dict(receipt)
    payload = {k: v for k, v in data.items() if k != "receipt_digest"}
    return digest(["tally.job_receipt/5.0.0", payload])


class IdempotentJobReceipt(_P5Contract):
    """Durable idempotent job lifecycle receipt with explicit cancellation and metering."""
    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    job_id: Key
    tenant_id: Key
    space_id: Key
    actor_id: ActorId
    kind: PlatformJobKind
    idempotency_key: IdemKey
    request_digest: str
    state: PlatformJobState
    attempt: StrictInt = Field(default=1, ge=1, le=32)
    deduplicated: StrictBool = False
    queries_charged: StrictInt = Field(default=0, ge=0)
    rows_charged: StrictInt = Field(default=0, ge=0)
    model_calls_charged: StrictInt = Field(default=0, ge=0)
    result_record_id: RefId | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    cancelled_at: AwareDatetime | None = None
    cancel_reason: Label | None = None
    failure_code: Key | None = None
    receipt_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_sha256(self.request_digest, "request_digest")
        created = _to_utc(self.created_at, "created_at")
        updated = _to_utc(self.updated_at, "updated_at")
        if updated < created:
            raise ValueError("updated_at 不得早于 created_at。")
        if self.state == "cancelled":
            if self.cancelled_at is None or not self.cancel_reason:
                raise ValueError("已取消任务必须记录 cancelled_at 与 cancel_reason。")
            cancelled = _to_utc(self.cancelled_at, "cancelled_at")
            if cancelled < created or cancelled > updated:
                raise ValueError("cancelled_at 必须位于 created_at 与 updated_at 之间。")
            if self.result_record_id is not None or self.failure_code is not None:
                raise ValueError("已取消任务不得携带 result_record_id 或 failure_code。")
        else:
            if self.cancelled_at is not None or self.cancel_reason is not None:
                raise ValueError("非取消状态不得携带 cancelled_at 或 cancel_reason。")
        if self.state == "failed":
            if not self.failure_code:
                raise ValueError("失败状态必须提供 failure_code。")
            if self.result_record_id is not None:
                raise ValueError("失败状态不得携带 result_record_id。")
        elif self.failure_code is not None:
            raise ValueError("非失败状态不得携带 failure_code。")
        if self.state in ("queued", "running") and self.result_record_id is not None:
            raise ValueError("未完成任务不得提前携带 result_record_id。")
        if self.state == "succeeded" and not self.result_record_id:
            raise ValueError("已完成任务必须绑定已封存的 result_record_id。")
        _require_sha256(self.receipt_digest, "receipt_digest")
        if self.receipt_digest != compute_job_receipt_digest(self):
            raise ValueError("receipt_digest 与任务回执内容不匹配。")
        return self


def seal_job_receipt(**kwargs: Any) -> IdempotentJobReceipt:
    raw = {k: v for k, v in kwargs.items() if k != "receipt_digest"}
    raw["edition"] = PLATFORM_EDITION_V5
    return _seal_model(IdempotentJobReceipt, "tally.job_receipt/5.0.0", "receipt_digest", raw)


def compute_audit_event_digest(event: AuditMetricEvent | dict[str, Any]) -> str:
    data = event.wire() if isinstance(event, AuditMetricEvent) else dict(event)
    payload = {k: v for k, v in data.items() if k != "event_digest"}
    return digest(["tally.audit_event/5.0.0", payload])


class AuditMetricEvent(_P5Contract):
    """Secret-free structured audit and observability event (scalar metadata only)."""
    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    event_id: Key
    tenant_id: Key
    space_id: Key
    actor_id: ActorId
    surface: CutoverSurface
    category: AuditCategory
    action: Key
    outcome: AuditOutcome
    latency_ms: StrictInt = Field(default=0, ge=0)
    queries_count: StrictInt = Field(default=0, ge=0)
    rows_count: StrictInt = Field(default=0, ge=0)
    model_calls_count: StrictInt = Field(default=0, ge=0)
    refusal_code: Key | None = None
    metadata: dict[Key, str | StrictInt | StrictBool | None] = Field(default_factory=dict, max_length=24)
    recorded_at: AwareDatetime
    event_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _to_utc(self.recorded_at, "recorded_at")
        if self.outcome == "refused" and not self.refusal_code:
            raise ValueError("outcome='refused' 时必须提供 refusal_code。")
        if self.outcome in ("allowed", "succeeded") and self.refusal_code is not None:
            raise ValueError("成功或放行事件不得携带 refusal_code。")
        _require_sha256(self.event_digest, "event_digest")
        if self.event_digest != compute_audit_event_digest(self):
            raise ValueError("event_digest 与审计事件内容不匹配。")
        return self


def seal_audit_event(**kwargs: Any) -> AuditMetricEvent:
    raw = {k: v for k, v in kwargs.items() if k != "event_digest"}
    raw["edition"] = PLATFORM_EDITION_V5
    return _seal_model(AuditMetricEvent, "tally.audit_event/5.0.0", "event_digest", raw)


# ---------------------------------------------------------------------------
# 3. Loss-Disclosed External Semantic Exchange Adapter Seam (R-P5-3)
# ---------------------------------------------------------------------------

class LossDisclosure(_P5Contract):
    """Explicit semantic loss or scope restriction incurred during external exchange."""
    element_path: Member
    feature: Key
    severity: LossSeverity
    reason: Label
    affected_operations: list[OperationCode] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_unique(self.affected_operations, "affected_operations")
        return self


def compute_exchange_digest(envelope: SemanticExchangeEnvelope | dict[str, Any]) -> str:
    data = envelope.wire() if isinstance(envelope, SemanticExchangeEnvelope) else dict(envelope)
    payload = {k: v for k, v in data.items() if k != "envelope_digest"}
    return digest(["tally.exchange_envelope/5.0.0", payload])


class SemanticExchangeEnvelope(Contract):
    """Signed bidirectional exchange artifact with mandatory loss disclosure and verbatim payload keys."""
    # Disable global whitespace stripping so payload keys/values (e.g. {"metrics": 7, " metrics ": 41})
    # are NEVER silently stripped or merged during round-trip validation.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False, revalidate_instances="always")

    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    exchange_id: Key
    format: ExchangeFormat
    format_version: FormatVersion
    direction: Literal["export", "import"]
    tenant_id: Key
    space_id: Key
    source_definition_digest: str
    equivalence: ExchangeEquivalence
    executable_in_tse: StrictBool
    auto_published: StrictBool = False
    no_silent_numeric_drift: StrictBool = True
    payload: Json
    losses: list[LossDisclosure] = Field(default_factory=list, max_length=64)
    envelope_digest: str

    @field_validator("payload", mode="before")
    @classmethod
    def _validate_raw_payload(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            raise ValueError("payload 必须为 JSON 对象。")
        _validate_json_value(value, "payload")
        return value

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_sha256(self.source_definition_digest, "source_definition_digest")
        _validate_json_value(self.payload, "payload")
        if not self.no_silent_numeric_drift:
            raise ValueError("no_silent_numeric_drift 必须始终为 True，禁止静默改数。")
        if self.auto_published:
            raise ValueError("语义交换信封禁止自动发布，必须经治理复核。")
        has_blocking = any(item.severity == "blocking" for item in self.losses)
        has_scoped = any(item.severity == "scoped" for item in self.losses)
        if self.equivalence == "full_equivalent":
            if has_blocking or has_scoped:
                raise ValueError("full_equivalent 不允许包含 scoped 或 blocking 语义损失。")
        elif self.equivalence == "scoped_equivalent":
            if has_blocking or not has_scoped:
                raise ValueError("scoped_equivalent 必须包含 scoped 损失且不得包含 blocking 损失。")
        else:
            if not has_blocking:
                raise ValueError("roundtrip_only 或 unsupported 必须至少记录一条 blocking 损失说明。")
            if self.executable_in_tse:
                raise ValueError("roundtrip_only 或 unsupported 禁止标记为 executable_in_tse=True。")
        if has_blocking and self.executable_in_tse:
            raise ValueError("存在 blocking 语义损失时禁止在 TSE 中直接执行。")
        _require_sha256(self.envelope_digest, "envelope_digest")
        if self.envelope_digest != compute_exchange_digest(self):
            raise ValueError("envelope_digest 与语义交换信封内容不匹配。")
        return self


def seal_exchange_envelope(**kwargs: Any) -> SemanticExchangeEnvelope:
    raw = {k: v for k, v in kwargs.items() if k != "envelope_digest"}
    raw["edition"] = PLATFORM_EDITION_V5
    return _seal_model(SemanticExchangeEnvelope, "tally.exchange_envelope/5.0.0", "envelope_digest", raw)


# ---------------------------------------------------------------------------
# 4. Frozen-Core Blind Enterprise Acceptance Harness (R-P5-4, R-P5-7)
# ---------------------------------------------------------------------------

class FrozenCoreFileHash(_P5Contract):
    """SHA-256 hash entry for one frozen core file."""
    relative_path: RelPath
    sha256: str
    byte_size: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_canonical_relpath(self.relative_path, "relative_path")
        _require_sha256(self.sha256, "sha256")
        return self


def compute_frozen_core_digest(manifest: FrozenCoreManifest | dict[str, Any]) -> str:
    """Timestamp-independent cryptographic identity of frozen core files and roots."""
    data = manifest.wire() if isinstance(manifest, FrozenCoreManifest) else dict(manifest)
    core_payload = {
        "edition": data["edition"],
        "git_commit": data["git_commit"],
        "core_roots": data["core_roots"],
        "files": data["files"],
    }
    return digest(["tally.frozen_core/5.0.0", core_payload])


def compute_frozen_manifest_digest(manifest: FrozenCoreManifest | dict[str, Any]) -> str:
    """Full snapshot seal including captured_at and stable core_digest."""
    data = manifest.wire() if isinstance(manifest, FrozenCoreManifest) else dict(manifest)
    payload = {k: v for k, v in data.items() if k != "manifest_digest"}
    return digest(["tally.frozen_manifest/5.0.0", payload])


class FrozenCoreManifest(_P5Contract):
    """Cryptographic hash pin of core engine, prompts, and built-in assets before/after blind run."""
    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    git_commit: str
    captured_at: AwareDatetime
    core_roots: list[RelPath] = Field(min_length=1, max_length=16)
    files: list[FrozenCoreFileHash] = Field(min_length=1, max_length=2000)
    core_digest: str
    manifest_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if not _COMMIT_RE.fullmatch(self.git_commit):
            raise ValueError("git_commit 必须为 40 位小写十六进制提交哈希。")
        _to_utc(self.captured_at, "captured_at")
        _require_unique(self.core_roots, "core_roots")
        for root in self.core_roots:
            _require_canonical_relpath(root, "core_roots")
        paths = [item.relative_path for item in self.files]
        _require_unique(paths, "files")
        if paths != sorted(paths):
            raise ValueError("files 必须按 relative_path 严格升序排列。")
        for path in paths:
            if not any(path == r or path.startswith(r + "/") for r in self.core_roots):
                raise ValueError(f"冻结文件 {path} 不在声明的 core_roots 范围内。")
        _require_sha256(self.core_digest, "core_digest")
        if self.core_digest != compute_frozen_core_digest(self):
            raise ValueError("core_digest 与冻结核心文件哈希集合不匹配。")
        _require_sha256(self.manifest_digest, "manifest_digest")
        if self.manifest_digest != compute_frozen_manifest_digest(self):
            raise ValueError("manifest_digest 与冻结核心清单内容不匹配。")
        return self


def seal_frozen_manifest(**kwargs: Any) -> FrozenCoreManifest:
    raw = {k: v for k, v in kwargs.items() if k not in ("core_digest", "manifest_digest")}
    raw["edition"] = PLATFORM_EDITION_V5
    unsealed = _UNSEALED_CACHE.get(FrozenCoreManifest)
    if unsealed is None:
        class _UnsealedManifest(FrozenCoreManifest):
            @model_validator(mode="after")
            def _validate(self) -> Self:  # type: ignore[override]
                return self

        _UNSEALED_CACHE[FrozenCoreManifest] = unsealed = _UnsealedManifest
    probe = unsealed.model_validate({**raw, "core_digest": "0" * 64, "manifest_digest": "0" * 64})
    wire = probe.wire()
    core_digest = compute_frozen_core_digest(wire)
    wire["core_digest"] = core_digest
    wire.pop("manifest_digest", None)
    manifest_digest = compute_frozen_manifest_digest(wire)
    return FrozenCoreManifest.model_validate({**wire, "manifest_digest": manifest_digest})


class BlindEnterpriseCaseSpec(_P5Contract):
    """Generic blind acceptance case declaration pinned to a pre-run stable frozen core digest."""
    case_id: Key
    tenant_id: Key
    space_id: Key
    unseen_domain_tag: Key
    database_dialects: list[DatabaseDialect] = Field(min_length=1, max_length=3)
    required_stages: list[BlindStageKind] = Field(min_length=1, max_length=7)
    expected_refusal_controls: list[Key] = Field(min_length=1, max_length=16)
    frozen_core_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_unique(self.database_dialects, "database_dialects")
        _require_unique(self.required_stages, "required_stages")
        _require_unique(self.expected_refusal_controls, "expected_refusal_controls")
        _require_sha256(self.frozen_core_digest, "frozen_core_digest")
        return self


class BlindStageReceipt(_P5Contract):
    """Outcome and offline verification proof for one stage of a blind enterprise acceptance run."""
    stage: BlindStageKind
    passed: StrictBool
    offline_verify_passed: StrictBool
    zero_business_db_opens_on_verify: StrictBool
    masking_clean: StrictBool
    record_ids: list[RefId] = Field(default_factory=list, max_length=32)
    detail: Label

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_unique(self.record_ids, "record_ids")
        if self.passed and not self.record_ids:
            raise ValueError("通过的盲验阶段必须绑定至少一条已封存 record_id。")
        return self


def compute_blind_receipt_digest(receipt: BlindAcceptanceReceipt | dict[str, Any]) -> str:
    data = receipt.wire() if isinstance(receipt, BlindAcceptanceReceipt) else dict(receipt)
    payload = {k: v for k, v in data.items() if k != "receipt_digest"}
    return digest(["tally.blind_receipt/5.0.0", payload])


class BlindAcceptanceReceipt(_P5Contract):
    """Signed Chapter-12 blind enterprise acceptance verdict enforcing correctness, usefulness, and generality."""
    edition: Literal["tally.platform/5.0.0"] = PLATFORM_EDITION_V5
    receipt_id: Key
    case_id: Key
    tenant_id: Key
    space_id: Key
    frozen_core_digest_before: str
    frozen_core_digest_after: str
    frozen_manifest_digest_before: str
    frozen_manifest_digest_after: str
    generality_zero_core_edits: StrictBool
    database_dialects_verified: list[DatabaseDialect] = Field(min_length=1, max_length=3)
    stages: list[BlindStageReceipt] = Field(min_length=1, max_length=7)
    refusal_controls_verified: list[Key] = Field(default_factory=list, max_length=16)
    correctness_floor_violations: StrictInt = Field(ge=0)
    historical_tags_replayed: list[RefId] = Field(default_factory=list, max_length=8)
    accepted: StrictBool
    executed_at: AwareDatetime
    receipt_digest: str

    @model_validator(mode="after")
    def _validate(self) -> Self:
        _require_sha256(self.frozen_core_digest_before, "frozen_core_digest_before")
        _require_sha256(self.frozen_core_digest_after, "frozen_core_digest_after")
        _require_sha256(self.frozen_manifest_digest_before, "frozen_manifest_digest_before")
        _require_sha256(self.frozen_manifest_digest_after, "frozen_manifest_digest_after")
        _to_utc(self.executed_at, "executed_at")
        _require_unique(self.database_dialects_verified, "database_dialects_verified")
        _require_unique([item.stage for item in self.stages], "stages")
        _require_unique(self.refusal_controls_verified, "refusal_controls_verified")
        _require_unique(self.historical_tags_replayed, "historical_tags_replayed")
        same_core = self.frozen_core_digest_before == self.frozen_core_digest_after
        if self.generality_zero_core_edits != same_core:
            raise ValueError("generality_zero_core_edits 必须与执行前后稳定核心摘要 core_digest 一致。")
        if self.accepted:
            if not self.generality_zero_core_edits:
                raise ValueError("盲验期间核心代码发生改动，禁止签发 accepted=True。")
            if self.correctness_floor_violations != 0:
                raise ValueError("存在正确性底线违规，禁止签发 accepted=True。")
            if not self.refusal_controls_verified:
                raise ValueError("签发 accepted=True 时必须至少验证一项负向拒收控制。")
            for item in self.stages:
                if not (
                    item.passed
                    and item.offline_verify_passed
                    and item.zero_business_db_opens_on_verify
                    and item.masking_clean
                    and item.record_ids
                ):
                    raise ValueError(f"阶段 {item.stage} 未同时满足执行通过、离线验真、零查库复核与脱敏要求。")
        _require_sha256(self.receipt_digest, "receipt_digest")
        if self.receipt_digest != compute_blind_receipt_digest(self):
            raise ValueError("receipt_digest 与盲验回执内容不匹配。")
        return self


def seal_blind_acceptance_receipt(**kwargs: Any) -> BlindAcceptanceReceipt:
    raw = {k: v for k, v in kwargs.items() if k != "receipt_digest"}
    raw["edition"] = PLATFORM_EDITION_V5
    return _seal_model(BlindAcceptanceReceipt, "tally.blind_receipt/5.0.0", "receipt_digest", raw)


# ---------------------------------------------------------------------------
# 5. Cross-Module Runtime Protocols (W1-W4 Parallel Implementation Seams)
# ---------------------------------------------------------------------------

@runtime_checkable
class CutoverRouter(Protocol):
    async def get_entry(
        self, tenant_id: str, space_id: str, object_id: str, purpose: CutoverPurpose
    ) -> CutoverRegistryEntry | None: ...

    async def set_entry(self, entry: CutoverRegistryEntry) -> CutoverRegistryEntry: ...

    async def resolve_route(
        self,
        *,
        surface: CutoverSurface,
        tenant_id: str,
        space_id: str,
        object_id: str,
        purpose: CutoverPurpose,
        authorized: bool = True,
        unmapped_filters: list[str] | None = None,
    ) -> CutoverRouteDecision: ...


@runtime_checkable
class TenantPlatformService(Protocol):
    async def upsert_policy(self, policy: TenantWorkspacePolicy) -> TenantWorkspacePolicy: ...

    async def check_quota(
        self,
        *,
        tenant_id: str,
        space_id: str,
        actor_id: str,
        source_ids: list[str],
        requested_rows: int = 0,
        requested_model_calls: int = 0,
    ) -> TenantQuotaDecision: ...

    async def reserve_job(
        self,
        *,
        tenant_id: str,
        space_id: str,
        actor_id: str,
        kind: PlatformJobKind,
        idempotency_key: str,
        request_digest: str,
    ) -> IdempotentJobReceipt: ...

    async def cancel_job(
        self, *, tenant_id: str, space_id: str, job_id: str, reason: str
    ) -> IdempotentJobReceipt: ...

    async def record_audit(self, event: AuditMetricEvent) -> AuditMetricEvent: ...


@runtime_checkable
class SemanticExchangeAdapter(Protocol):
    format: ExchangeFormat
    format_version: str

    def export_definition(
        self,
        definition: Json,
        *,
        exchange_id: str,
        tenant_id: str,
        space_id: str,
    ) -> SemanticExchangeEnvelope: ...

    def import_definition(
        self,
        payload: Json,
        *,
        exchange_id: str,
        tenant_id: str,
        space_id: str,
    ) -> SemanticExchangeEnvelope: ...

    def verify_exchange_offline(self, envelope: SemanticExchangeEnvelope | Json) -> SemanticExchangeEnvelope: ...


@runtime_checkable
class BlindAcceptanceRunner(Protocol):
    def snapshot_frozen_core(
        self, repo_root: str, *, git_commit: str, core_roots: list[str]
    ) -> FrozenCoreManifest: ...

    def verify_receipt_offline(
        self,
        receipt: BlindAcceptanceReceipt | Json,
        *,
        spec: BlindEnterpriseCaseSpec,
        manifest_before: FrozenCoreManifest,
        manifest_after: FrozenCoreManifest,
    ) -> BlindAcceptanceReceipt: ...
