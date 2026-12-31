"""Tier-3 Phase 4 Frozen Contracts: Cross-Evidence Investigation, Closed-Coverage Log Proofs & Amendment Loop.

Strictly acyclic layering: imports ONLY `contracts` and lower-tier `v2_contracts` modules
(`tsm_ir`, `proofs`, `tse_plan`, `host_storage`, `phase2_temporal`, `phase3_planning`).
NEVER imports `tally.tae`, `tally.tse`, or `tally.host`.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Any, Literal, Protocol, Self, runtime_checkable

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from ..contracts import Contract, Json, Key, Label, Member, digest

INVESTIGATION_EDITION_V4 = "tae.investigation/4.0.0"

EvidenceDirection = Literal["unobserved", "supported", "refuted", "conflicted"]
HypothesisStatus = Literal["active", "supported", "refuted", "conflicted", "deferred", "withdrawn"]
HypothesisOrigin = Literal[
    "driver_edge",
    "data_quality",
    "definition_defect",
    "llm_proposed",
    "mechanism_template",
]
StoppingReason = Literal[
    "confirmed",
    "refuted",
    "budget_exhausted",
    "evidence_unavailable",
    "definition_amendment_required",
    "conflict_requires_review",
    "user_stopped",
]
MaterialActionKind = Literal[
    "same_version_partition_completion",
    "late_arriving_evidence",
    "cross_version_restatement",
]
ClaimTierV4 = Literal[
    "math_contribution",
    "statistical_association",
    "mechanism_evidence",
    "human_confirmation",
    "causal_intervention",
]

_Span = tuple[datetime, datetime]


def _to_utc(dt: datetime, field_name: str) -> datetime:
    if dt.utcoffset() is None:
        raise ValueError(f"{field_name} 必须携带显式时区偏移。")
    try:
        return dt.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError(f"{field_name} 转换 UTC 时发生时间溢出。") from exc


def _require_non_blank(value: str, field_name: str) -> None:
    if not value or not value.strip():
        raise ValueError(f"{field_name} 不得为空白字符串。")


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


def _json_equal(left: Any, right: Any) -> bool:
    """Type-aware JSON equality (never equates bool True/False with int 1/0)."""
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    return left == right


def _merge_spans(spans: list[_Span]) -> list[_Span]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[_Span] = [ordered[0]]
    for a, b in ordered[1:]:
        if merged[-1][1] < a:
            merged.append((a, b))
        elif b > merged[-1][1]:
            merged[-1] = (merged[-1][0], b)
    return merged


def _intersect_spans(left: list[_Span], right: list[_Span]) -> list[_Span]:
    out: list[_Span] = []
    i = j = 0
    while i < len(left) and j < len(right):
        a = max(left[i][0], right[j][0])
        b = min(left[i][1], right[j][1])
        if a < b:
            out.append((a, b))
        if left[i][1] <= right[j][1]:
            i += 1
        else:
            j += 1
    return out


def _span_minutes(spans: list[_Span]) -> Fraction:
    total = Fraction(0)
    for a, b in spans:
        delta = b - a
        micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
        total += Fraction(micros, 60_000_000)
    return total


def _event_overlaps(ev: LogEventMatch, w_start: datetime, w_end: datetime) -> bool:
    ev_start = _to_utc(ev.start_utc, "ev.start_utc")
    ev_end = _to_utc(ev.end_utc, "ev.end_utc")
    return ev_end > w_start and ev_start < w_end


def compute_log_coverage_digest(
    *,
    proof_id: str,
    binding_id: str,
    source_id: str,
    source_origin_id: str,
    independent_of_fact_sources: bool,
    window_start: datetime,
    window_end: datetime,
    known_at: datetime,
    late_minutes: int,
    watermark_utc: datetime | None,
    obligation_proven: bool,
    visibility_proven: bool,
    closed_watermark_proven: bool,
    detection_capability_proven: bool,
    absent_refutation_allowed: bool,
    scanned_rows: int,
    matched_events: int,
    support_events: int,
    refute_events: int,
    truncated: bool,
    statement_digest: str,
) -> str:
    """Canonical SHA-256 digest for `LogCoverageProof` shared across W1–W4 and offline verify."""
    return digest(
        {
            "kind": "tally.log_coverage_proof/4",
            "proof_id": proof_id,
            "binding_id": binding_id,
            "source_id": source_id,
            "source_origin_id": source_origin_id,
            "independent_of_fact_sources": independent_of_fact_sources,
            "window_start": _to_utc(window_start, "window_start").isoformat(),
            "window_end": _to_utc(window_end, "window_end").isoformat(),
            "known_at": _to_utc(known_at, "known_at").isoformat(),
            "late_minutes": late_minutes,
            "watermark_utc": _to_utc(watermark_utc, "watermark_utc").isoformat()
            if watermark_utc is not None
            else None,
            "obligation_proven": obligation_proven,
            "visibility_proven": visibility_proven,
            "closed_watermark_proven": closed_watermark_proven,
            "detection_capability_proven": detection_capability_proven,
            "absent_refutation_allowed": absent_refutation_allowed,
            "scanned_rows": scanned_rows,
            "matched_events": matched_events,
            "support_events": support_events,
            "refute_events": refute_events,
            "truncated": truncated,
            "statement_digest": statement_digest,
        }
    )


def compute_log_probe_digest(
    *,
    probe_id: str,
    binding_id: str,
    subject: str,
    coverage_proof: LogCoverageProof,
    events: list[LogEventMatch],
    support_count: int,
    refute_count: int,
    overlap_minutes: str | None,
) -> str:
    """Canonical SHA-256 receipt digest for `LogProbeResult`."""
    return digest(
        {
            "kind": "tally.log_probe_result/4",
            "probe_id": probe_id,
            "binding_id": binding_id,
            "subject": subject,
            "coverage_proof_digest": coverage_proof.proof_digest,
            "events": [e.wire() for e in events],
            "support_count": support_count,
            "refute_count": refute_count,
            "overlap_minutes": overlap_minutes,
        }
    )


def compute_knowledge_diff_digest(
    *,
    preview_id: str,
    base_release_id: str,
    local_release_id: str,
    proposal_id: str,
    changes: list[KnowledgeDiffChange],
    invalidated_release_ids: list[str],
    invalidated_record_ids: list[str],
    preserved_record_ids: list[str],
    local_exceptions_preserved: list[str],
) -> str:
    """Canonical SHA-256 digest for `KnowledgeDiffPreview`."""
    return digest(
        {
            "kind": "tally.knowledge_diff_preview/4",
            "preview_id": preview_id,
            "base_release_id": base_release_id,
            "local_release_id": local_release_id,
            "proposal_id": proposal_id,
            "changes": [c.wire() for c in changes],
            "invalidated_release_ids": invalidated_release_ids,
            "invalidated_record_ids": invalidated_record_ids,
            "preserved_record_ids": preserved_record_ids,
            "local_exceptions_preserved": local_exceptions_preserved,
        }
    )


def compute_investigation_digest(body_wire: Json) -> str:
    """Canonical SHA-256 envelope seal for `InvestigationPlanV4` over its canonical body wire."""
    sealed = {k: v for k, v in body_wire.items() if k != "envelope_digest"}
    return digest({"kind": "tally.investigation_envelope/4", "payload": sealed})


class EvidenceRef(Contract):
    """Immutable reference binding a hypothesis assertion to certified facts, logs, or documents."""

    ref_id: Member
    kind: Literal[
        "observation",
        "analysis",
        "log_probe",
        "assurance_proof",
        "control_check",
        "document_citation",
    ]
    record_id: Member
    source_origin_id: Member
    independent_of_fact_sources: StrictBool
    evidence_digest: str = Field(min_length=16, max_length=128)
    captured_at: AwareDatetime
    valid_until: AwareDatetime | None = None
    summary: str = Field(default="", max_length=400)

    @model_validator(mode="after")
    def validate_ref(self) -> Self:
        _require_non_blank(self.evidence_digest, "evidence_digest")
        captured = _to_utc(self.captured_at, "captured_at")
        if self.valid_until is not None:
            until = _to_utc(self.valid_until, "valid_until")
            if until < captured:
                raise ValueError("valid_until 不得早于 captured_at。")
        return self


class LogSourceBinding(Contract):
    """Authorized read-only log/event connector binding (distinct from business fact bindings)."""

    binding_id: Key
    source_id: Member
    source_origin_id: Member
    table: Member
    event_id_column: Member
    subject_column: Member
    status_column: Member
    event_start_column: Member
    event_end_column: Member
    known_at_column: Member
    revision_column: Member | None = None
    cancelled_column: Member | None = None
    time_kind: Literal["timestamp", "datetime", "date"] = "timestamp"
    support_statuses: list[Member] = Field(default_factory=list, max_length=32)
    refute_statuses: list[Member] = Field(default_factory=list, max_length=32)
    window_statuses: list[Member] = Field(default_factory=list, max_length=16)
    response_statuses: list[Member] = Field(default_factory=list, max_length=16)
    late_minutes: StrictInt = Field(default=0, ge=0, le=525_600)
    obligation_attested: StrictBool = False
    visibility_attested: StrictBool = False
    detection_capability_attested: StrictBool = False
    independent_of_fact_sources: StrictBool = True
    snapshot_id: Member | None = None

    @model_validator(mode="after")
    def validate_statuses(self) -> Self:
        if not self.support_statuses and not self.refute_statuses:
            raise ValueError("日志绑定必须声明至少一个 support_statuses 或 refute_statuses。")
        buckets = [
            ("support_statuses", self.support_statuses),
            ("refute_statuses", self.refute_statuses),
            ("window_statuses", self.window_statuses),
            ("response_statuses", self.response_statuses),
        ]
        seen: dict[str, str] = {}
        for name, items in buckets:
            if len(set(items)) != len(items):
                raise ValueError(f"{name} 不得包含重复状态。")
            for status in items:
                if status in seen:
                    raise ValueError(f"状态 {status} 同时出现在 {seen[status]} 与 {name}，角色冲突。")
                seen[status] = name
        return self


class LogCoverageProof(Contract):
    """Four-condition closed-coverage proof required before absent logs may act as refutation."""

    proof_id: Member
    binding_id: Key
    source_id: Member
    source_origin_id: Member
    independent_of_fact_sources: StrictBool
    window_start: AwareDatetime
    window_end: AwareDatetime
    known_at: AwareDatetime
    late_minutes: StrictInt = Field(default=0, ge=0, le=525_600)
    watermark_utc: AwareDatetime | None = None
    obligation_proven: StrictBool
    visibility_proven: StrictBool
    closed_watermark_proven: StrictBool
    detection_capability_proven: StrictBool
    absent_refutation_allowed: StrictBool
    scanned_rows: StrictInt = Field(ge=0)
    matched_events: StrictInt = Field(ge=0)
    support_events: StrictInt = Field(default=0, ge=0)
    refute_events: StrictInt = Field(default=0, ge=0)
    truncated: StrictBool = False
    statement_digest: str = Field(min_length=16, max_length=128)
    proof_digest: str = Field(min_length=16, max_length=128)
    gaps: list[str] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def enforce_four_condition_gate(self) -> Self:
        _require_non_blank(self.statement_digest, "statement_digest")
        _require_non_blank(self.proof_digest, "proof_digest")
        start = _to_utc(self.window_start, "window_start")
        end = _to_utc(self.window_end, "window_end")
        known = _to_utc(self.known_at, "known_at")
        if start >= end:
            raise ValueError("日志覆盖证明的 window_start 必须早于 window_end。")
        if known < start:
            raise ValueError("日志覆盖证明的 known_at 不得早于 window_start。")
        if self.matched_events > self.scanned_rows:
            raise ValueError("matched_events 不得超过 scanned_rows。")
        if self.support_events + self.refute_events > self.matched_events:
            raise ValueError("support_events + refute_events 不得超过 matched_events。")

        try:
            maturity_deadline = end + timedelta(minutes=self.late_minutes)
        except OverflowError as exc:
            raise ValueError("窗口迟报截止时间溢出。") from exc

        wm_utc = _to_utc(self.watermark_utc, "watermark_utc") if self.watermark_utc is not None else None
        can_close = (
            wm_utc is not None
            and wm_utc >= maturity_deadline
            and known >= maturity_deadline
            and not self.truncated
        )
        if self.closed_watermark_proven and not can_close:
            raise ValueError(
                "closed_watermark_proven=True 要求 watermark_utc 与 known_at 均达到 window_end + late_minutes 且未截断。"
            )

        expected_allowed = bool(
            self.obligation_proven
            and self.visibility_proven
            and self.closed_watermark_proven
            and self.detection_capability_proven
            and not self.truncated
        )
        if self.absent_refutation_allowed != expected_allowed:
            raise ValueError(
                "absent_refutation_allowed 必须严格等于四条件（登记义务、可见性、闭合水位、检测能力）全部成立且未截断。"
            )
        if not expected_allowed and not any(g.strip() for g in self.gaps):
            raise ValueError("未满足闭环覆盖反证四条件时必须在 gaps 中说明缺失前提。")
        if any(not g.strip() for g in self.gaps):
            raise ValueError("gaps 不得包含空白字符串。")

        expected_digest = compute_log_coverage_digest(
            proof_id=self.proof_id,
            binding_id=self.binding_id,
            source_id=self.source_id,
            source_origin_id=self.source_origin_id,
            independent_of_fact_sources=self.independent_of_fact_sources,
            window_start=self.window_start,
            window_end=self.window_end,
            known_at=self.known_at,
            late_minutes=self.late_minutes,
            watermark_utc=self.watermark_utc,
            obligation_proven=self.obligation_proven,
            visibility_proven=self.visibility_proven,
            closed_watermark_proven=self.closed_watermark_proven,
            detection_capability_proven=self.detection_capability_proven,
            absent_refutation_allowed=self.absent_refutation_allowed,
            scanned_rows=self.scanned_rows,
            matched_events=self.matched_events,
            support_events=self.support_events,
            refute_events=self.refute_events,
            truncated=self.truncated,
            statement_digest=self.statement_digest,
        )
        if self.proof_digest != expected_digest:
            raise ValueError("LogCoverageProof.proof_digest 与规范覆盖证明摘要不一致。")
        return self


class LogEventMatch(Contract):
    """One deterministic read-only log/event record bound to its source coordinate."""

    event_id: Member
    stream_digest: str = Field(min_length=16, max_length=128)
    binding_id: Key
    source_id: Member
    source_origin_id: Member
    subject: Member
    status: Member
    role: Literal["support", "refute", "window", "response", "neutral"]
    start_utc: AwareDatetime
    end_utc: AwareDatetime
    known_at_utc: AwareDatetime
    coordinate: tuple[Member, StrictInt]
    revision: Member | None = None

    @model_validator(mode="after")
    def validate_event(self) -> Self:
        _require_non_blank(self.stream_digest, "stream_digest")
        start = _to_utc(self.start_utc, "start_utc")
        end = _to_utc(self.end_utc, "end_utc")
        _to_utc(self.known_at_utc, "known_at_utc")
        if start >= end:
            raise ValueError("事件 start_utc 必须早于 end_utc。")
        if self.coordinate[1] < 0:
            raise ValueError("事件 coordinate 行索引必须 >= 0。")
        return self


class LogProbeResult(Contract):
    """Sealed read-only log probe result linking events, coverage proof, and exposure boundary."""

    probe_id: Member
    binding_id: Key
    subject: Member
    coverage_proof: LogCoverageProof
    events: list[LogEventMatch] = Field(default_factory=list, max_length=10_000)
    support_count: StrictInt = Field(ge=0)
    refute_count: StrictInt = Field(ge=0)
    overlap_minutes: str | None = Field(default=None, max_length=64)
    elapsed_exposure_only_notice: str = Field(
        default="暴露或重合时长仅说明观测窗口内存在记录，禁止换算为实际损失或因果份额。",
        min_length=8,
        max_length=400,
    )
    receipt_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_probe(self) -> Self:
        _require_non_blank(self.elapsed_exposure_only_notice, "elapsed_exposure_only_notice")
        _require_non_blank(self.receipt_digest, "receipt_digest")
        cp = self.coverage_proof
        if cp.binding_id != self.binding_id:
            raise ValueError("LogProbeResult.binding_id 与 coverage_proof.binding_id 不一致。")
        win_start = _to_utc(cp.window_start, "window_start")
        win_end = _to_utc(cp.window_end, "window_end")
        known_at = _to_utc(cp.known_at, "known_at")
        seen_keys: set[tuple[str, str]] = set()
        support_spans: list[_Span] = []
        window_spans: list[_Span] = []
        response_spans: list[_Span] = []
        for ev in self.events:
            key = (ev.stream_digest, ev.event_id)
            if key in seen_keys:
                raise ValueError(f"探测结果包含重复事件身份 {key}。")
            seen_keys.add(key)
            if ev.binding_id != self.binding_id:
                raise ValueError("事件 binding_id 与探测绑定不一致。")
            if ev.source_id != cp.source_id or ev.source_origin_id != cp.source_origin_id:
                raise ValueError("事件来源标识与覆盖证明不一致。")
            if ev.subject != self.subject:
                raise ValueError("事件 subject 与探测对象不一致。")
            if _to_utc(ev.known_at_utc, "known_at_utc") > known_at:
                raise ValueError("事件 known_at_utc 晚于探测知识截止时点。")
            ev_start = _to_utc(ev.start_utc, "start_utc")
            ev_end = _to_utc(ev.end_utc, "end_utc")
            if ev_end <= win_start or ev_start >= win_end:
                raise ValueError("事件区间与探测窗口无交集。")
            clipped = (max(ev_start, win_start), min(ev_end, win_end))
            if ev.role == "support":
                support_spans.append(clipped)
            elif ev.role == "window":
                window_spans.append(clipped)
            elif ev.role == "response":
                response_spans.append(clipped)

        actual_support = len(support_spans)
        actual_refute = sum(1 for e in self.events if e.role == "refute")
        if self.support_count != actual_support or self.refute_count != actual_refute:
            raise ValueError("support_count / refute_count 与事件列表实际角色计数不一致。")
        if (
            len(self.events) != cp.matched_events
            or cp.support_events != actual_support
            or cp.refute_events != actual_refute
        ):
            raise ValueError("coverage_proof 事件计数与 LogProbeResult.events 不一致。")

        if self.overlap_minutes is not None:
            try:
                val = Fraction(self.overlap_minutes)
            except (ValueError, ZeroDivisionError) as exc:
                raise ValueError("overlap_minutes 必须为合法精确有理数字符串。") from exc
            if val < 0:
                raise ValueError("overlap_minutes 不得为负数。")
            sup_merged = _merge_spans(support_spans)
            eff_merged = _intersect_spans(sup_merged, _merge_spans(window_spans)) if window_spans else sup_merged
            effective_minutes = _span_minutes(eff_merged)
            if val > effective_minutes:
                raise ValueError(
                    f"overlap_minutes={self.overlap_minutes} 超出窗口内有效支持事件合并时长 {effective_minutes}。"
                )
            if response_spans:
                resp_minutes = _span_minutes(_intersect_spans(eff_merged, _merge_spans(response_spans)))
                if val not in (effective_minutes, resp_minutes):
                    raise ValueError("overlap_minutes 必须等于有效暴露时长或与应对事件的重合时长。")
            elif val != effective_minutes:
                raise ValueError(
                    f"overlap_minutes={self.overlap_minutes} 与窗口内有效支持事件合并时长 {effective_minutes} 不一致。"
                )

        expected_digest = compute_log_probe_digest(
            probe_id=self.probe_id,
            binding_id=self.binding_id,
            subject=self.subject,
            coverage_proof=self.coverage_proof,
            events=self.events,
            support_count=self.support_count,
            refute_count=self.refute_count,
            overlap_minutes=self.overlap_minutes,
        )
        if self.receipt_digest != expected_digest:
            raise ValueError("LogProbeResult.receipt_digest 与规范探测摘要不一致。")
        return self


class EvidencePrediction(Contract):
    """Falsifiable prediction derived from a hypothesis with strict support/refute/coverage gates."""

    prediction_id: Key
    hypothesis_id: Key
    subject: Member
    target_role: Key
    window_start: AwareDatetime
    window_end: AwareDatetime
    expected_outcome: Literal["present", "absent", "nonzero_delta", "threshold_exceeded"]
    required_for_hypothesis: StrictBool = True
    discriminates_against: list[Key] = Field(default_factory=list, max_length=16)
    log_binding_id: Key | None = None
    direction: EvidenceDirection = "unobserved"
    support_refs: list[EvidenceRef] = Field(default_factory=list, max_length=32)
    refute_refs: list[EvidenceRef] = Field(default_factory=list, max_length=32)
    coverage_proof: LogCoverageProof | None = None
    distinct_independent_origins: StrictInt = Field(default=0, ge=0)

    @model_validator(mode="after")
    def enforce_direction_and_independence(self) -> Self:
        start = _to_utc(self.window_start, "window_start")
        end = _to_utc(self.window_end, "window_end")
        if start >= end:
            raise ValueError("预测窗口 window_start 必须早于 window_end。")
        if self.hypothesis_id in self.discriminates_against:
            raise ValueError("discriminates_against 不得引用所属假设自身。")
        if len(set(self.discriminates_against)) != len(self.discriminates_against):
            raise ValueError("discriminates_against 不得包含重复假设 ID。")

        all_refs = self.support_refs + self.refute_refs
        ref_ids = [r.ref_id for r in all_refs]
        if len(set(ref_ids)) != len(ref_ids):
            raise ValueError("同一预测下 support_refs 与 refute_refs 不得包含重复 ref_id。")

        if self.coverage_proof is not None:
            cp = self.coverage_proof
            if self.log_binding_id is not None and cp.binding_id != self.log_binding_id:
                raise ValueError("coverage_proof.binding_id 与预测的 log_binding_id 不一致。")
            cp_start = _to_utc(cp.window_start, "cp.window_start")
            cp_end = _to_utc(cp.window_end, "cp.window_end")
            if cp_start > start or cp_end < end:
                raise ValueError("coverage_proof 时间范围未完整覆盖预测窗口。")
            if cp_start == start and cp_end == end:
                if self.expected_outcome != "absent":
                    if cp.support_events > 0 and cp.refute_events > 0 and self.direction != "conflicted":
                        raise ValueError("覆盖证明窗口内同时包含支持与反驳事件时，direction 必须为 conflicted。")
                    if cp.refute_events > 0 and self.direction == "supported":
                        raise ValueError("覆盖证明窗口内存在反驳事件时不得标记为 supported。")
                    if cp.support_events > 0 and self.direction == "refuted":
                        raise ValueError("覆盖证明窗口内存在支持事件时不得标记为 refuted。")
                elif (cp.support_events > 0 or cp.refute_events > 0) and self.direction == "supported":
                    raise ValueError("expected_outcome='absent' 且覆盖证明窗口内存在命中事件时不得标记为 supported。")

        has_sup = bool(self.support_refs)
        has_ref = bool(self.refute_refs)
        if has_sup and has_ref:
            if self.direction != "conflicted":
                raise ValueError("同时存在支持与反驳证据时，direction 必须为 conflicted（支持与反证不得抵消）。")
        elif has_sup:
            if self.direction != "supported":
                raise ValueError("仅存在支持证据时，direction 必须为 supported。")
        elif has_ref:
            if self.direction != "refuted":
                raise ValueError("仅存在反驳证据时，direction 必须为 refuted。")
        else:
            absent_refutable = (
                self.expected_outcome == "present"
                and self.coverage_proof is not None
                and self.coverage_proof.absent_refutation_allowed
                and self.coverage_proof.support_events == 0
            )
            absent_confirmable = (
                self.expected_outcome == "absent"
                and self.coverage_proof is not None
                and self.coverage_proof.absent_refutation_allowed
                and self.coverage_proof.matched_events == 0
            )
            if self.direction == "refuted":
                if not absent_refutable:
                    raise ValueError(
                        "无直接反证记录时，仅当 expected_outcome='present' 且四条件闭环覆盖证明"
                        "（absent_refutation_allowed=True 且 support_events=0）成立时才允许标记 refuted；"
                        "否则必须保持 unobserved。"
                    )
            elif self.direction == "supported":
                if not absent_confirmable:
                    raise ValueError(
                        "无支持证据引用时，仅当 expected_outcome='absent' 且四条件闭环覆盖证明"
                        "（absent_refutation_allowed=True 且 matched_events=0）成立时才允许标记 supported。"
                    )
            elif self.direction != "unobserved":
                raise ValueError("无证据引用时 direction 只能为 unobserved（或满足闭环覆盖条件的 refuted/supported）。")

        expected_origins = len({r.source_origin_id for r in all_refs if r.independent_of_fact_sources})
        if self.distinct_independent_origins != expected_origins:
            raise ValueError(
                f"distinct_independent_origins={self.distinct_independent_origins} 与独立来源去重数 {expected_origins} 不一致。"
            )
        return self


class HypothesisInstance(Contract):
    """One competing business, data-quality, or definition-defect hypothesis with falsifiable predictions."""

    hypothesis_id: Key
    label: Label
    proposition: str = Field(min_length=4, max_length=600)
    origin: HypothesisOrigin
    status: HypothesisStatus = "active"
    subject: Member
    metric_release_id: Member
    predictions: list[EvidencePrediction] = Field(min_length=1, max_length=16)
    required_prerequisites: list[str] = Field(default_factory=list, max_length=16)
    preconditions_met: StrictBool = True
    alternative_hypothesis_ids: list[Key] = Field(default_factory=list, max_length=16)
    mechanism_template_id: Key | None = None
    is_definition_defect: StrictBool = False
    claim_limit: str = Field(
        default="仅依据已核验观测与受控只读日志判断机制佐证方向，不自动构成因果干预份额，仍保留未知替代机制可能。",
        min_length=8,
        max_length=400,
    )

    @model_validator(mode="after")
    def validate_hypothesis_status(self) -> Self:
        _require_non_blank(self.proposition, "proposition")
        _require_non_blank(self.claim_limit, "claim_limit")
        if self.hypothesis_id in self.alternative_hypothesis_ids:
            raise ValueError("alternative_hypothesis_ids 不得引用假设自身。")
        if len(set(self.alternative_hypothesis_ids)) != len(self.alternative_hypothesis_ids):
            raise ValueError("alternative_hypothesis_ids 不得重复。")
        if self.origin == "mechanism_template" and not self.mechanism_template_id:
            raise ValueError("来自机制模板的假设必须绑定 mechanism_template_id。")
        if self.is_definition_defect and self.origin not in ("definition_defect", "llm_proposed", "data_quality"):
            raise ValueError("is_definition_defect=True 仅允许用于 definition_defect / llm_proposed / data_quality 来源。")

        seen_preds: set[str] = set()
        for pred in self.predictions:
            if pred.hypothesis_id != self.hypothesis_id:
                raise ValueError(f"预测 {pred.prediction_id} 的 hypothesis_id 与所属假设 {self.hypothesis_id} 不一致。")
            if pred.subject != self.subject:
                raise ValueError(f"预测 {pred.prediction_id} 的 subject 与所属假设 {self.hypothesis_id} 不一致。")
            if pred.prediction_id in seen_preds:
                raise ValueError(f"假设 {self.hypothesis_id} 存在重复预测 ID {pred.prediction_id}。")
            seen_preds.add(pred.prediction_id)

        if self.status != "withdrawn":
            dirs = [p.direction for p in self.predictions]
            req_preds = [p for p in self.predictions if p.required_for_hypothesis]
            has_conflict = "conflicted" in dirs or ("supported" in dirs and "refuted" in dirs)
            req_refuted = any(p.direction == "refuted" for p in req_preds)
            if has_conflict:
                if self.status != "conflicted":
                    raise ValueError("存在冲突预测或同时存在支持与反驳预测时，假设状态必须为 conflicted。")
            elif req_refuted:
                if self.status != "refuted":
                    raise ValueError("必要预测已被证伪时，假设状态必须为 refuted。")
            elif self.status == "supported":
                if not self.preconditions_met:
                    raise ValueError("preconditions_met=False 时不得将假设标记为 supported。")
                if not any(d == "supported" for d in dirs):
                    raise ValueError("假设标记为 supported 至少需要一条 supported 预测。")
                if any(p.direction != "supported" for p in req_preds):
                    raise ValueError("假设标记为 supported 要求全部必要预测均为 supported。")
            elif self.status == "refuted":
                if not any(d == "refuted" for d in dirs):
                    raise ValueError("无任何 refuted 预测时不得将假设标记为 refuted。")
            elif self.status == "conflicted":
                raise ValueError("无冲突预测时不得将假设标记为 conflicted。")
        return self


class InvestigationBudget(Contract):
    """Hard resource bounds enforced across dynamic multi-round investigation."""

    max_rounds: StrictInt = Field(default=6, ge=1, le=16)
    max_model_calls: StrictInt = Field(default=8, ge=0, le=24)
    max_queries: StrictInt = Field(default=12, ge=1, le=32)
    max_rows: StrictInt = Field(default=50_000, ge=1, le=200_000)
    max_wall_ms: StrictInt = Field(default=120_000, ge=1_000, le=600_000)
    max_hypotheses: StrictInt = Field(default=8, ge=1, le=16)


class BudgetConsumption(Contract):
    """Actual metered resource usage accumulated across investigation rounds (exact integers)."""

    rounds_used: StrictInt = Field(default=0, ge=0)
    model_calls_used: StrictInt = Field(default=0, ge=0)
    queries_used: StrictInt = Field(default=0, ge=0)
    rows_read: StrictInt = Field(default=0, ge=0)
    wall_ms: StrictInt = Field(default=0, ge=0)


class InvestigationStep(Contract):
    """One append-only planned or executed step in a multi-round investigation."""

    step_index: StrictInt = Field(ge=0)
    round_number: StrictInt = Field(ge=1)
    action_kind: Literal[
        "log_probe",
        "metric_observation",
        "assurance_check",
        "control_reconcile",
        "definition_check",
        "llm_propose",
        "human_clarify",
    ]
    target_hypothesis_ids: list[Key] = Field(min_length=1, max_length=16)
    discriminating_prediction_ids: list[Key] = Field(default_factory=list, max_length=16)
    expected_discriminating_pairs: StrictInt = Field(default=0, ge=0)
    estimated_cost: StrictInt = Field(default=1, ge=1, le=100)
    executed: StrictBool = False
    probe_result_id: Member | None = None
    outcome_summary: str = Field(default="", max_length=500)
    step_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_step(self) -> Self:
        _require_non_blank(self.step_digest, "step_digest")
        if len(set(self.target_hypothesis_ids)) != len(self.target_hypothesis_ids):
            raise ValueError("target_hypothesis_ids 不得重复。")
        if len(set(self.discriminating_prediction_ids)) != len(self.discriminating_prediction_ids):
            raise ValueError("discriminating_prediction_ids 不得重复。")
        if self.probe_result_id is not None and not self.executed:
            raise ValueError("未执行步骤不得绑定 probe_result_id。")
        if self.probe_result_id is not None and self.action_kind != "log_probe":
            raise ValueError("仅 action_kind='log_probe' 步骤允许绑定 probe_result_id。")
        if self.action_kind == "log_probe" and self.executed and self.probe_result_id is None:
            raise ValueError("已执行的 log_probe 步骤必须绑定 probe_result_id。")
        return self


class InvestigationRedirect(Contract):
    """Auditable record proving evidence-driven redirection from one hypothesis to another."""

    redirect_id: Member
    at_round: StrictInt = Field(ge=1)
    from_hypothesis_id: Key
    to_hypothesis_id: Key
    trigger_prediction_id: Key
    trigger_evidence_direction: Literal["refuted", "conflicted", "supported"]
    trigger_evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=16)
    trigger_coverage_proof_id: Member | None = None
    reason: str = Field(min_length=4, max_length=500)
    redirect_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_redirect(self) -> Self:
        _require_non_blank(self.reason, "reason")
        _require_non_blank(self.redirect_digest, "redirect_digest")
        if self.from_hypothesis_id == self.to_hypothesis_id:
            raise ValueError("调查改向必须指向不同于原假设的目标假设。")
        if self.trigger_evidence_direction == "refuted":
            if not self.trigger_evidence_refs and not self.trigger_coverage_proof_id:
                raise ValueError("基于证伪触发的改向必须提供 trigger_evidence_refs 或闭环覆盖证明 trigger_coverage_proof_id。")
        else:
            if not self.trigger_evidence_refs:
                raise ValueError("基于冲突或支持触发的改向必须提供非空 trigger_evidence_refs。")
        return self


class MaterialUpdateRecord(Contract):
    """Strict three-way separation of partition completion, late-arriving evidence, and restatement."""

    update_id: Member
    kind: MaterialActionKind
    base_release_id: Member
    target_release_id: Member
    base_record_id: Member | None = None
    new_record_id: Member | None = None
    prior_known_at: AwareDatetime | None = None
    new_known_at: AwareDatetime | None = None
    preserves_prior_comparison: StrictBool
    triggers_recomputation: Literal["partition_only", "hypothesis_update_only", "full_restatement"]
    affected_claim_ids: list[Member] = Field(default_factory=list, max_length=64)
    preserved_claim_ids: list[Member] = Field(default_factory=list, max_length=64)
    summary: str = Field(min_length=4, max_length=500)

    @model_validator(mode="after")
    def enforce_three_material_separation(self) -> Self:
        _require_non_blank(self.summary, "summary")
        if set(self.affected_claim_ids) & set(self.preserved_claim_ids):
            raise ValueError("affected_claim_ids 与 preserved_claim_ids 不得重叠。")
        if self.kind == "same_version_partition_completion":
            if self.target_release_id != self.base_release_id:
                raise ValueError("同版分区补证必须保持同一发布版本。")
            if not self.preserves_prior_comparison or self.triggers_recomputation != "partition_only":
                raise ValueError("同版分区补证必须保留原比较且仅重算分区（partition_only）。")
        elif self.kind == "late_arriving_evidence":
            if self.target_release_id != self.base_release_id:
                raise ValueError("迟到证据更新必须保持同一发布版本。")
            if self.prior_known_at is None or self.new_known_at is None:
                raise ValueError("迟到证据更新必须记录 prior_known_at 与 new_known_at。")
            if _to_utc(self.new_known_at, "new_known_at") <= _to_utc(self.prior_known_at, "prior_known_at"):
                raise ValueError("迟到证据更新的 new_known_at 必须严格晚于 prior_known_at。")
            if not self.preserves_prior_comparison or self.triggers_recomputation != "hypothesis_update_only":
                raise ValueError("迟到机制证据必须保留既有数学比较且仅更新假设判断（hypothesis_update_only）。")
        else:
            if self.target_release_id == self.base_release_id:
                raise ValueError("跨版重述必须指向新的目标发布版本 target_release_id。")
            if self.preserves_prior_comparison or self.triggers_recomputation != "full_restatement":
                raise ValueError("跨版重述必须标记 preserves_prior_comparison=False 与 full_restatement。")
        return self


class ClaimPauseNotice(Contract):
    """Automatic selective pause of claims depending on a proven definition/mapping defect."""

    pause_id: Member
    investigation_id: Member
    release_id: Member
    defect_hypothesis_id: Key
    affected_record_ids: list[Member] = Field(min_length=1, max_length=128)
    affected_claim_ids: list[Member] = Field(min_length=1, max_length=128)
    preserved_record_ids: list[Member] = Field(default_factory=list, max_length=128)
    counterexample_refs: list[EvidenceRef] = Field(min_length=1, max_length=16)
    reason: str = Field(min_length=4, max_length=500)
    status: Literal["paused", "resolved_by_restatement", "dismissed"] = "paused"

    @model_validator(mode="after")
    def validate_pause(self) -> Self:
        _require_non_blank(self.reason, "reason")
        if len(set(self.affected_record_ids)) != len(self.affected_record_ids):
            raise ValueError("affected_record_ids 不得重复。")
        if len(set(self.affected_claim_ids)) != len(self.affected_claim_ids):
            raise ValueError("affected_claim_ids 不得重复。")
        if set(self.affected_record_ids) & set(self.preserved_record_ids):
            raise ValueError("同一记录不得同时出现在 affected_record_ids 与 preserved_record_ids。")
        return self


class ModelingAmendmentProposal(Contract):
    """Structured, cited definition/binding amendment routed back to modeling & governance."""

    proposal_id: Member
    investigation_id: Member
    source_release_id: Member
    target_object_id: Member
    pause_id: Member
    defect_kind: Literal[
        "qualification_rule",
        "role_mapping",
        "entity_relation",
        "control_binding",
        "unit_or_formula",
    ]
    original_rule_ref: str = Field(min_length=1, max_length=256)
    proposed_patch: Json = Field(default_factory=dict)
    counterexample_refs: list[EvidenceRef] = Field(min_length=1, max_length=16)
    estimated_impact_summary: str = Field(min_length=4, max_length=500)
    status: Literal["draft_proposal", "submitted_to_study", "approved_published", "rejected"] = "draft_proposal"
    linked_study_id: Member | None = None
    published_release_id: Member | None = None

    @model_validator(mode="after")
    def validate_proposal(self) -> Self:
        _require_non_blank(self.original_rule_ref, "original_rule_ref")
        _require_non_blank(self.estimated_impact_summary, "estimated_impact_summary")
        if not self.proposed_patch:
            raise ValueError("proposed_patch 不得为空。")
        _validate_json_value(self.proposed_patch, "proposed_patch")
        if self.status == "submitted_to_study" and not self.linked_study_id:
            raise ValueError("submitted_to_study 状态必须绑定 linked_study_id。")
        if self.status == "approved_published":
            if not self.published_release_id or self.published_release_id == self.source_release_id:
                raise ValueError("approved_published 状态必须绑定不同于原版本的 published_release_id。")
        return self


class KnowledgeDiffChange(Contract):
    """One atomic entry in a three-way knowledge diff (`base` vs `local` vs `proposed`)."""

    path: str = Field(min_length=1, max_length=256)
    change_kind: Literal["added", "removed", "modified", "conflict"]
    base_value: Any = None
    local_value: Any = None
    proposed_value: Any = None
    conflict_reason: str | None = Field(default=None, max_length=400)

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        _require_non_blank(self.path, "path")
        _validate_json_value(self.base_value, "base_value")
        _validate_json_value(self.local_value, "local_value")
        _validate_json_value(self.proposed_value, "proposed_value")

        local_changed = not _json_equal(self.local_value, self.base_value)
        proposed_changed = not _json_equal(self.proposed_value, self.base_value)
        divergent = local_changed and proposed_changed and not _json_equal(self.local_value, self.proposed_value)

        if divergent:
            if self.change_kind != "conflict":
                raise ValueError(
                    f"路径 {self.path} 上 local 与 proposed 相对 base 发生不一致修改，change_kind 必须为 conflict。"
                )
            _require_non_blank(self.conflict_reason or "", "conflict_reason")
        elif self.change_kind == "conflict":
            raise ValueError(f"路径 {self.path} 不存在三方分歧冲突，不得标记为 conflict。")
        elif self.change_kind == "added":
            if self.base_value is not None or self.proposed_value is None:
                raise ValueError("change_kind='added' 要求 base_value 为 None 且 proposed_value 非 None。")
        elif self.change_kind == "removed":
            if self.base_value is None or self.proposed_value is not None:
                raise ValueError("change_kind='removed' 要求 base_value 非 None 且 proposed_value 为 None。")
        elif self.change_kind == "modified":
            if self.base_value is None or self.proposed_value is None or not proposed_changed:
                raise ValueError("change_kind='modified' 要求 base_value 与 proposed_value 均非 None 且存在实质变更。")
        return self


class KnowledgeDiffPreview(Contract):
    """Three-way knowledge diff & selective invalidation preview preserving unaffected records."""

    preview_id: Member
    base_release_id: Member
    local_release_id: Member
    proposal_id: Member
    changes: list[KnowledgeDiffChange] = Field(default_factory=list, max_length=128)
    has_conflicts: StrictBool = False
    invalidated_release_ids: list[Member] = Field(default_factory=list, max_length=64)
    invalidated_record_ids: list[Member] = Field(default_factory=list, max_length=256)
    preserved_record_ids: list[Member] = Field(default_factory=list, max_length=256)
    local_exceptions_preserved: list[str] = Field(default_factory=list, max_length=64)
    diff_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_diff_preview(self) -> Self:
        _require_non_blank(self.diff_digest, "diff_digest")
        paths = [c.path for c in self.changes]
        if len(set(paths)) != len(paths):
            raise ValueError("changes 不得包含重复路径。")
        if len(set(self.invalidated_release_ids)) != len(self.invalidated_release_ids):
            raise ValueError("invalidated_release_ids 不得重复。")
        if len(set(self.invalidated_record_ids)) != len(self.invalidated_record_ids):
            raise ValueError("invalidated_record_ids 不得重复。")
        if len(set(self.preserved_record_ids)) != len(self.preserved_record_ids):
            raise ValueError("preserved_record_ids 不得重复。")
        actual_conflicts = any(c.change_kind == "conflict" for c in self.changes)
        if self.has_conflicts != actual_conflicts:
            raise ValueError("has_conflicts 必须与 changes 中是否存在 conflict 严格一致。")
        if set(self.invalidated_record_ids) & set(self.preserved_record_ids):
            raise ValueError("invalidated_record_ids 与 preserved_record_ids 不得重叠（必须选择性失效）。")
        expected_digest = compute_knowledge_diff_digest(
            preview_id=self.preview_id,
            base_release_id=self.base_release_id,
            local_release_id=self.local_release_id,
            proposal_id=self.proposal_id,
            changes=self.changes,
            invalidated_release_ids=self.invalidated_release_ids,
            invalidated_record_ids=self.invalidated_record_ids,
            preserved_record_ids=self.preserved_record_ids,
            local_exceptions_preserved=self.local_exceptions_preserved,
        )
        if self.diff_digest != expected_digest:
            raise ValueError("KnowledgeDiffPreview.diff_digest 与规范差异摘要不一致。")
        return self


class MechanismTemplate(Contract):
    """Conditional reusable mechanism template (explicit preconditions; never defaults prior incidents)."""

    template_id: Key
    name: Label
    applicable_metric_kinds: list[Key] = Field(min_length=1, max_length=16)
    preconditions: list[str] = Field(min_length=1, max_length=16)
    discriminating_predictions: list[str] = Field(min_length=1, max_length=16)
    evidence_acquisition_spec: Json = Field(default_factory=dict)
    failure_conditions: list[str] = Field(min_length=1, max_length=16)
    counterexample_patterns: list[str] = Field(default_factory=list, max_length=16)
    approved_by: Member
    approved_at: AwareDatetime
    never_default_conclusion: StrictBool = True
    sanitized_no_client_facts: StrictBool = True
    origin_investigation_id: Member | None = None

    @model_validator(mode="after")
    def validate_template(self) -> Self:
        _to_utc(self.approved_at, "approved_at")
        _validate_json_value(self.evidence_acquisition_spec, "evidence_acquisition_spec")
        if not self.never_default_conclusion:
            raise ValueError("MechanismTemplate 必须保持 never_default_conclusion=True（禁止把历史结论设为默认结论）。")
        if not self.sanitized_no_client_facts:
            raise ValueError("MechanismTemplate 必须保持 sanitized_no_client_facts=True（禁止夹带具体客户实例事实）。")
        for field_name, items in (
            ("preconditions", self.preconditions),
            ("discriminating_predictions", self.discriminating_predictions),
            ("failure_conditions", self.failure_conditions),
            ("counterexample_patterns", self.counterexample_patterns),
        ):
            if any(not item.strip() for item in items):
                raise ValueError(f"{field_name} 不得包含空白项。")
        return self


class CausalClaimBoundary(Contract):
    """Enforces separation of math contribution, association, mechanism evidence, and causal intervention."""

    claim_tier: ClaimTierV4 = "mechanism_evidence"
    causal_intervention_allowed: StrictBool = False
    auto_causal_estimation_blocked: StrictBool = True
    overlap_minutes_converted_to_share: StrictBool = False
    unknown_mechanisms_retained: StrictBool = True
    intervention_design_ref: Member | None = None
    sensitivity_review_ref: Member | None = None
    disclosure: str = Field(
        default="数学贡献、统计关联与机制佐证分列出具；重叠或暴露时长不得换算为因果份额，且保留未知替代机制可能。",
        min_length=8,
        max_length=400,
    )

    @model_validator(mode="after")
    def enforce_causal_boundary(self) -> Self:
        _require_non_blank(self.disclosure, "disclosure")
        if self.overlap_minutes_converted_to_share:
            raise ValueError("严格禁止将时间重叠或暴露时长换算为因果份额。")
        if not self.auto_causal_estimation_blocked:
            raise ValueError("Phase 4 核心禁止自动开放因果干预效应估计（auto_causal_estimation_blocked 必须为 True）。")
        if not self.unknown_mechanisms_retained:
            raise ValueError("即使仅剩单一候选假设，也必须保留未知替代机制可能（unknown_mechanisms_retained=True）。")
        if self.causal_intervention_allowed:
            if (
                self.claim_tier != "causal_intervention"
                or not self.intervention_design_ref
                or not self.sensitivity_review_ref
            ):
                raise ValueError("causal_intervention_allowed=True 仅在独立干预设计与敏感性审查引用齐备时成立。")
        elif self.claim_tier == "causal_intervention":
            raise ValueError("claim_tier='causal_intervention' 必须同时满足 causal_intervention_allowed=True。")
        return self


class _InvestigationPlanBody(Contract):
    """Unsealed body of `InvestigationPlanV4` containing every structural & semantic invariant."""

    edition: Literal["tae.investigation/4.0.0"] = INVESTIGATION_EDITION_V4
    investigation_id: Member
    plan_revision: StrictInt = Field(ge=1)
    parent_plan_revision: StrictInt | None = Field(default=None, ge=1)
    anchor_record_id: Member | None = None
    release_id: Member
    subject: Member
    window_start: AwareDatetime
    window_end: AwareDatetime
    known_at: AwareDatetime
    budget: InvestigationBudget
    consumed: BudgetConsumption
    hypotheses: list[HypothesisInstance] = Field(min_length=1, max_length=16)
    steps: list[InvestigationStep] = Field(default_factory=list, max_length=64)
    redirects: list[InvestigationRedirect] = Field(default_factory=list, max_length=32)
    probes: list[LogProbeResult] = Field(default_factory=list, max_length=64)
    material_updates: list[MaterialUpdateRecord] = Field(default_factory=list, max_length=32)
    claim_pauses: list[ClaimPauseNotice] = Field(default_factory=list, max_length=32)
    amendment_proposals: list[ModelingAmendmentProposal] = Field(default_factory=list, max_length=32)
    causal_boundary: CausalClaimBoundary = Field(default_factory=CausalClaimBoundary)
    stopping_reason: StoppingReason | None = None
    stopping_explanation: str = Field(default="", max_length=500)
    unknown_alternatives_notice: str = Field(
        default="除已检查的竞争假设外，仍保留尚未建模或缺乏证据覆盖的未知替代机制可能。",
        min_length=8,
        max_length=400,
    )

    @model_validator(mode="after")
    def validate_plan_body(self) -> Self:
        _require_non_blank(self.unknown_alternatives_notice, "unknown_alternatives_notice")
        start = _to_utc(self.window_start, "window_start")
        end = _to_utc(self.window_end, "window_end")
        known = _to_utc(self.known_at, "known_at")
        if start >= end:
            raise ValueError("调查窗口 window_start 必须早于 window_end。")
        if known < start:
            raise ValueError("调查知识截止时点 known_at 不得早于 window_start。")
        if self.parent_plan_revision is not None and self.parent_plan_revision >= self.plan_revision:
            raise ValueError("parent_plan_revision 必须严格小于 plan_revision。")

        # Budget enforcement & lower-bound accounting against actual probes and executed steps
        if self.consumed.rounds_used > self.budget.max_rounds:
            raise ValueError("rounds_used 超出 budget.max_rounds。")
        if self.consumed.model_calls_used > self.budget.max_model_calls:
            raise ValueError("model_calls_used 超出 budget.max_model_calls。")
        if self.consumed.queries_used > self.budget.max_queries:
            raise ValueError("queries_used 超出 budget.max_queries。")
        if self.consumed.rows_read > self.budget.max_rows:
            raise ValueError("rows_read 超出 budget.max_rows。")
        if self.consumed.wall_ms > self.budget.max_wall_ms:
            raise ValueError("wall_ms 超出 budget.max_wall_ms。")
        if len(self.hypotheses) > self.budget.max_hypotheses:
            raise ValueError("假设数量超出 budget.max_hypotheses。")

        executed_llm_steps = sum(1 for s in self.steps if s.executed and s.action_kind == "llm_propose")
        if self.consumed.model_calls_used < executed_llm_steps:
            raise ValueError("model_calls_used 不得小于已执行的 llm_propose 步骤数。")
        executed_query_steps = sum(
            1
            for s in self.steps
            if s.executed
            and s.action_kind in ("log_probe", "metric_observation", "assurance_check", "control_reconcile")
        )
        if self.consumed.queries_used < max(len(self.probes), executed_query_steps):
            raise ValueError("queries_used 不得小于已封存日志探测数或已执行查询步骤数。")
        total_scanned = sum(p.coverage_proof.scanned_rows for p in self.probes)
        if self.consumed.rows_read < total_scanned:
            raise ValueError("rows_read 不得小于已封存日志探测扫描总行数。")

        # Index hypotheses & predictions; enforce subject, release, and window scope
        hyp_map: dict[str, HypothesisInstance] = {}
        pred_map: dict[str, EvidencePrediction] = {}
        for h in self.hypotheses:
            if h.hypothesis_id in hyp_map:
                raise ValueError(f"重复假设 ID {h.hypothesis_id}。")
            if h.subject != self.subject:
                raise ValueError(f"假设 {h.hypothesis_id} 的 subject ({h.subject}) 与调查目标 ({self.subject}) 不一致。")
            if h.metric_release_id != self.release_id:
                raise ValueError(
                    f"假设 {h.hypothesis_id} 的 metric_release_id ({h.metric_release_id}) 与调查发布 ({self.release_id}) 不一致。"
                )
            hyp_map[h.hypothesis_id] = h
            for p in h.predictions:
                if p.prediction_id in pred_map:
                    raise ValueError(f"全局重复预测 ID {p.prediction_id}。")
                p_start = _to_utc(p.window_start, "p.window_start")
                p_end = _to_utc(p.window_end, "p.window_end")
                if p_start < start or p_end > end:
                    raise ValueError(f"预测 {p.prediction_id} 的时间窗口超出调查获批窗口。")
                pred_map[p.prediction_id] = p

        for h in self.hypotheses:
            for alt in h.alternative_hypothesis_ids:
                if alt not in hyp_map:
                    raise ValueError(f"假设 {h.hypothesis_id} 引用了不存在的替代假设 {alt}。")
            for p in h.predictions:
                for other in p.discriminates_against:
                    if other not in hyp_map:
                        raise ValueError(f"预测 {p.prediction_id} 引用了不存在的区分假设 {other}。")

        probe_map: dict[str, LogProbeResult] = {}
        proof_map: dict[str, LogCoverageProof] = {}
        proof_to_probe: dict[str, LogProbeResult] = {}
        for probe in self.probes:
            if probe.probe_id in probe_map:
                raise ValueError(f"重复探测 ID {probe.probe_id}。")
            if probe.coverage_proof.proof_id in proof_map:
                raise ValueError(f"重复覆盖证明 ID {probe.coverage_proof.proof_id}。")
            if probe.subject != self.subject:
                raise ValueError(f"探测 {probe.probe_id} 的 subject ({probe.subject}) 与调查目标 ({self.subject}) 不一致。")
            if _to_utc(probe.coverage_proof.known_at, "probe.known_at") > known:
                raise ValueError(f"探测 {probe.probe_id} 的 known_at 晚于调查截止时点。")
            probe_map[probe.probe_id] = probe
            proof_map[probe.coverage_proof.proof_id] = probe.coverage_proof
            proof_to_probe[probe.coverage_proof.proof_id] = probe

        def _validate_evidence_ref_against_probes(ref: EvidenceRef, context_label: str) -> LogProbeResult | None:
            if _to_utc(ref.captured_at, f"{context_label}.captured_at") > known:
                raise ValueError(f"{context_label} 的证据引用 {ref.ref_id} captured_at 晚于调查截止时点。")
            if ref.kind == "log_probe":
                probe = probe_map.get(ref.record_id)
                if probe is None:
                    raise ValueError(f"{context_label} 的日志证据引用 {ref.ref_id} 指向不存在的探测 {ref.record_id}。")
                if (
                    ref.source_origin_id != probe.coverage_proof.source_origin_id
                    or ref.independent_of_fact_sources != probe.coverage_proof.independent_of_fact_sources
                    or ref.evidence_digest != probe.receipt_digest
                ):
                    raise ValueError(f"{context_label} 的日志证据引用 {ref.ref_id} 与探测回执 {probe.probe_id} 不一致。")
                return probe
            return None

        # Verify prediction evidence references, in-window role matching, full absence coverage, and conflicts
        for h in self.hypotheses:
            for p in h.predictions:
                p_start = _to_utc(p.window_start, "p.window_start")
                p_end = _to_utc(p.window_end, "p.window_end")
                linked_probes: dict[str, LogProbeResult] = {}

                if p.coverage_proof is not None:
                    recorded = proof_map.get(p.coverage_proof.proof_id)
                    if recorded is None or recorded.wire() != p.coverage_proof.wire():
                        raise ValueError(f"预测 {p.prediction_id} 的 coverage_proof 未与已封存探测一致匹配。")
                    probe_for_proof = proof_to_probe[p.coverage_proof.proof_id]
                    if probe_for_proof.subject != p.subject:
                        raise ValueError(f"预测 {p.prediction_id} 的 subject 与覆盖证明所属探测对象不一致。")
                    linked_probes[probe_for_proof.probe_id] = probe_for_proof

                for bucket_name, refs in (("support", p.support_refs), ("refute", p.refute_refs)):
                    for ref in refs:
                        probe = _validate_evidence_ref_against_probes(ref, f"预测 {p.prediction_id}")
                        if probe is None:
                            continue
                        if probe.subject != p.subject:
                            raise ValueError(f"日志证据引用 {ref.ref_id} 的探测对象与预测 subject 不一致。")
                        if p.log_binding_id is not None and probe.binding_id != p.log_binding_id:
                            raise ValueError(f"日志证据引用 {ref.ref_id} 的 binding_id 与预测不一致。")
                        linked_probes[probe.probe_id] = probe

                        cp = probe.coverage_proof
                        cp_covers_pred = (
                            _to_utc(cp.window_start, "cp.window_start") <= p_start
                            and _to_utc(cp.window_end, "cp.window_end") >= p_end
                        )
                        in_sup = sum(
                            1 for e in probe.events if e.role == "support" and _event_overlaps(e, p_start, p_end)
                        )
                        in_ref = sum(
                            1 for e in probe.events if e.role == "refute" and _event_overlaps(e, p_start, p_end)
                        )
                        in_any = sum(1 for e in probe.events if _event_overlaps(e, p_start, p_end))
                        if bucket_name == "support":
                            valid_sup = (
                                in_sup > 0
                                if p.expected_outcome != "absent"
                                else (cp.absent_refutation_allowed and cp_covers_pred and in_any == 0)
                            )
                            if not valid_sup:
                                raise ValueError(
                                    f"日志探测 {probe.probe_id} 在预测窗口内不包含支持预测 {p.prediction_id} 的有效证据。"
                                )
                        else:
                            valid_ref = (
                                in_ref > 0
                                or (
                                    p.expected_outcome == "present"
                                    and cp.absent_refutation_allowed
                                    and cp_covers_pred
                                    and in_sup == 0
                                )
                                or (p.expected_outcome == "absent" and in_sup > 0)
                            )
                            if not valid_ref:
                                raise ValueError(
                                    f"日志探测 {probe.probe_id} 在预测窗口内不包含反驳预测 {p.prediction_id} 的有效证据。"
                                )

                # Derive conflict & consistency across ALL in-window roles of EVERY probe linked to prediction p
                if linked_probes:
                    any_in_sup = any(
                        any(e.role == "support" and _event_overlaps(e, p_start, p_end) for e in pr.events)
                        for pr in linked_probes.values()
                    )
                    any_in_ref = any(
                        any(e.role == "refute" and _event_overlaps(e, p_start, p_end) for e in pr.events)
                        for pr in linked_probes.values()
                    )
                    if p.expected_outcome != "absent":
                        if any_in_sup and any_in_ref and p.direction != "conflicted":
                            raise ValueError(
                                f"预测 {p.prediction_id} 关联探测在预测窗口内同时含支持与反驳事件，direction 必须为 conflicted。"
                            )
                        if any_in_ref and p.direction in ("supported", "unobserved"):
                            raise ValueError(
                                f"预测 {p.prediction_id} 关联探测在预测窗口内含反驳事件，不得标记为 {p.direction}。"
                            )
                        if any_in_sup and p.direction in ("refuted", "unobserved"):
                            raise ValueError(
                                f"预测 {p.prediction_id} 关联探测在预测窗口内含支持事件，不得标记为 {p.direction}。"
                            )
                    else:
                        if (any_in_sup or any_in_ref) and p.direction in ("supported", "unobserved"):
                            raise ValueError(
                                f"预测 {p.prediction_id} 预期 absent 但关联探测窗口内存在命中事件，不得标记为 {p.direction}。"
                            )

        # Steps ordering, monotonic rounds, probe timing, and cross-references
        probe_round: dict[str, int] = {}
        last_executed_round = 0
        for idx, step in enumerate(self.steps):
            if step.step_index != idx:
                raise ValueError(f"调查步骤序号必须连续递增（期望 {idx}，实际 {step.step_index}）。")
            if step.executed:
                if step.round_number > self.consumed.rounds_used:
                    raise ValueError(f"已执行步骤 {idx} 的 round_number 超出 consumed.rounds_used。")
                if step.round_number < last_executed_round:
                    raise ValueError(f"已执行步骤 {idx} 的 round_number ({step.round_number}) 早于前序已执行轮次 ({last_executed_round})。")
                last_executed_round = step.round_number
            for hid in step.target_hypothesis_ids:
                if hid not in hyp_map:
                    raise ValueError(f"步骤 {idx} 引用了不存在的假设 {hid}。")
            for pid in step.discriminating_prediction_ids:
                if pid not in pred_map:
                    raise ValueError(f"步骤 {idx} 引用了不存在的预测 {pid}。")
            if step.probe_result_id is not None:
                if step.probe_result_id not in probe_map:
                    raise ValueError(f"步骤 {idx} 引用了不存在的探测 {step.probe_result_id}。")
                if step.executed and step.action_kind == "log_probe":
                    if step.probe_result_id not in probe_round or step.round_number < probe_round[step.probe_result_id]:
                        probe_round[step.probe_result_id] = step.round_number

        for probe_id in probe_map:
            if probe_id not in probe_round:
                raise ValueError(f"探测 {probe_id} 必须由至少一条已执行的 log_probe 步骤产出。")

        # Redirects cross-verification including step-to-probe timing and directional trigger completeness
        seen_redirects: set[str] = set()
        for red in self.redirects:
            if red.redirect_id in seen_redirects:
                raise ValueError(f"重复改向 ID {red.redirect_id}。")
            seen_redirects.add(red.redirect_id)
            if red.at_round > self.consumed.rounds_used:
                raise ValueError(f"改向 {red.redirect_id} 的 at_round 超出 consumed.rounds_used。")
            if red.from_hypothesis_id not in hyp_map or red.to_hypothesis_id not in hyp_map:
                raise ValueError(f"改向 {red.redirect_id} 引用了不存在的假设。")
            pred = pred_map.get(red.trigger_prediction_id)
            if pred is None or pred.hypothesis_id != red.from_hypothesis_id:
                raise ValueError(f"改向 {red.redirect_id} 的触发预测不属于 from_hypothesis_id。")
            if pred.direction != red.trigger_evidence_direction:
                raise ValueError(f"改向 {red.redirect_id} 的触发方向与预测实际方向不一致。")
            sup_ref_wires = {r.ref_id: r.wire() for r in pred.support_refs}
            ref_ref_wires = {r.ref_id: r.wire() for r in pred.refute_refs}
            pred_ref_wires = {**sup_ref_wires, **ref_ref_wires}
            cited_sup = False
            cited_ref = False
            for tref in red.trigger_evidence_refs:
                tw = tref.wire()
                if pred_ref_wires.get(tref.ref_id) != tw:
                    raise ValueError(f"改向 {red.redirect_id} 引用的触发证据 {tref.ref_id} 不属于对应预测。")
                if sup_ref_wires.get(tref.ref_id) == tw:
                    cited_sup = True
                if ref_ref_wires.get(tref.ref_id) == tw:
                    cited_ref = True
                if tref.kind == "log_probe" and probe_round[tref.record_id] > red.at_round:
                    raise ValueError(
                        f"改向 {red.redirect_id} 发生于第 {red.at_round} 轮，早于触发探测 {tref.record_id} 的执行轮次 {probe_round[tref.record_id]}。"
                    )
            if red.trigger_coverage_proof_id is not None:
                if pred.coverage_proof is None or pred.coverage_proof.proof_id != red.trigger_coverage_proof_id:
                    raise ValueError(f"改向 {red.redirect_id} 的覆盖证明与触发预测不一致。")
                if not pred.coverage_proof.absent_refutation_allowed:
                    raise ValueError(f"改向 {red.redirect_id} 引用的覆盖证明未通过闭环反证四条件。")
                trig_probe = proof_to_probe[red.trigger_coverage_proof_id]
                if probe_round[trig_probe.probe_id] > red.at_round:
                    raise ValueError(
                        f"改向 {red.redirect_id} 发生于第 {red.at_round} 轮，早于触发探测 {trig_probe.probe_id} 的执行轮次 {probe_round[trig_probe.probe_id]}。"
                    )
            if red.trigger_evidence_direction == "conflicted":
                if not (cited_sup and cited_ref):
                    raise ValueError(f"冲突改向 {red.redirect_id} 必须同时引用触发预测的支持与反驳双方证据。")
            elif red.trigger_evidence_direction == "supported":
                if not cited_sup:
                    raise ValueError(f"支持触发改向 {red.redirect_id} 必须引用触发预测的支持证据。")
            elif red.trigger_evidence_direction == "refuted" and not cited_ref:
                if red.trigger_coverage_proof_id is None or pred.expected_outcome != "present":
                    raise ValueError(
                        f"无反驳证据引用的证伪改向 {red.redirect_id} 仅允许用于 expected_outcome='present' 且闭环零支持的覆盖证明。"
                    )
                trig_probe = proof_to_probe[red.trigger_coverage_proof_id]
                p_start = _to_utc(pred.window_start, "pred.window_start")
                p_end = _to_utc(pred.window_end, "pred.window_end")
                in_sup = sum(1 for e in trig_probe.events if e.role == "support" and _event_overlaps(e, p_start, p_end))
                if in_sup != 0:
                    raise ValueError(f"证伪改向 {red.redirect_id} 引用的覆盖证明窗口内存在支持事件。")

        # Material updates
        seen_updates: set[str] = set()
        for mu in self.material_updates:
            if mu.update_id in seen_updates:
                raise ValueError(f"重复材料更新 ID {mu.update_id}。")
            seen_updates.add(mu.update_id)
            if mu.base_release_id != self.release_id and mu.target_release_id != self.release_id:
                raise ValueError(f"材料更新 {mu.update_id} 与当前调查发布 {self.release_id} 无关。")
            if mu.new_known_at is not None and _to_utc(mu.new_known_at, "mu.new_known_at") > known:
                raise ValueError(f"材料更新 {mu.update_id} 的 new_known_at 晚于调查截止时点。")

        # Claim pauses & modeling amendment proposals (validated refs + mandatory per supported defect)
        pause_map: dict[str, ClaimPauseNotice] = {}
        defect_to_pauses: dict[str, set[str]] = {}
        for pause in self.claim_pauses:
            if pause.pause_id in pause_map:
                raise ValueError(f"重复声明暂停通知 {pause.pause_id}。")
            if pause.investigation_id != self.investigation_id or pause.release_id != self.release_id:
                raise ValueError(f"声明暂停通知 {pause.pause_id} 的调查或发布坐标不匹配。")
            dh = hyp_map.get(pause.defect_hypothesis_id)
            if dh is None or not dh.is_definition_defect or dh.status != "supported":
                raise ValueError(f"声明暂停通知 {pause.pause_id} 必须指向已获支持的 is_definition_defect 假设。")
            dh_ref_wires = {r.ref_id: r.wire() for p in dh.predictions for r in p.support_refs + p.refute_refs}
            for cref in pause.counterexample_refs:
                _validate_evidence_ref_against_probes(cref, f"声明暂停 {pause.pause_id}")
                if dh_ref_wires.get(cref.ref_id) != cref.wire():
                    raise ValueError(
                        f"声明暂停 {pause.pause_id} 的反例引用 {cref.ref_id} 未出现在缺陷假设 {dh.hypothesis_id} 的已核验预测证据中。"
                    )
            pause_map[pause.pause_id] = pause
            defect_to_pauses.setdefault(dh.hypothesis_id, set()).add(pause.pause_id)

        seen_proposals: set[str] = set()
        linked_pause_ids: set[str] = set()
        for prop in self.amendment_proposals:
            if prop.proposal_id in seen_proposals:
                raise ValueError(f"重复修订提案 {prop.proposal_id}。")
            seen_proposals.add(prop.proposal_id)
            if prop.investigation_id != self.investigation_id or prop.source_release_id != self.release_id:
                raise ValueError(f"修订提案 {prop.proposal_id} 的调查或原发布坐标不匹配。")
            linked_pause = pause_map.get(prop.pause_id)
            if linked_pause is None:
                raise ValueError(f"修订提案 {prop.proposal_id} 必须关联已登记的声明暂停通知 {prop.pause_id}。")
            dh = hyp_map[linked_pause.defect_hypothesis_id]
            dh_ref_wires = {r.ref_id: r.wire() for p in dh.predictions for r in p.support_refs + p.refute_refs}
            for cref in prop.counterexample_refs:
                _validate_evidence_ref_against_probes(cref, f"修订提案 {prop.proposal_id}")
                if dh_ref_wires.get(cref.ref_id) != cref.wire():
                    raise ValueError(
                        f"修订提案 {prop.proposal_id} 的反例引用 {cref.ref_id} 未出现在缺陷假设 {dh.hypothesis_id} 的已核验预测证据中。"
                    )
            linked_pause_ids.add(prop.pause_id)

        supported_defects = [
            h for h in self.hypotheses if h.status != "withdrawn" and h.is_definition_defect and h.status == "supported"
        ]
        for dh in supported_defects:
            dh_pauses = defect_to_pauses.get(dh.hypothesis_id, set())
            if not dh_pauses:
                raise ValueError(f"已获支持的定义缺陷假设 {dh.hypothesis_id} 必须附带对应的 ClaimPauseNotice。")
            if not (dh_pauses & linked_pause_ids):
                raise ValueError(
                    f"已获支持的定义缺陷假设 {dh.hypothesis_id} 必须附带关联其暂停通知的 ModelingAmendmentProposal。"
                )

        # Stopping reason consistency
        if self.stopping_reason is not None:
            _require_non_blank(self.stopping_explanation, "stopping_explanation")
            non_withdrawn = [h for h in self.hypotheses if h.status != "withdrawn"]
            if supported_defects and self.stopping_reason != "definition_amendment_required":
                raise ValueError(
                    "存在已获支持的定义缺陷假设时，结案 stopping_reason 必须为 definition_amendment_required。"
                )
            if self.stopping_reason == "confirmed":
                if not any(h.status == "supported" for h in non_withdrawn):
                    raise ValueError("stopping_reason='confirmed' 至少需要一个 supported 假设。")
                if any(h.status == "conflicted" for h in non_withdrawn):
                    raise ValueError("存在未解决 conflicted 假设时不得以 confirmed 结案。")
            elif self.stopping_reason == "refuted":
                if not non_withdrawn or not all(h.status == "refuted" for h in non_withdrawn):
                    raise ValueError("stopping_reason='refuted' 要求全部未撤回假设均已 refuted。")
            elif self.stopping_reason == "conflict_requires_review":
                if not any(h.status == "conflicted" for h in non_withdrawn):
                    raise ValueError("stopping_reason='conflict_requires_review' 必须存在 conflicted 假设。")
            elif self.stopping_reason == "definition_amendment_required":
                if not supported_defects or not self.claim_pauses or not self.amendment_proposals:
                    raise ValueError(
                        "stopping_reason='definition_amendment_required' 必须存在已获支持的定义缺陷假设、声明暂停及修订提案。"
                    )
        return self


class InvestigationPlanV4(_InvestigationPlanBody):
    """Self-verifying, offline-replayable multi-round investigation envelope (`tae.investigation/4.0.0`)."""

    envelope_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def verify_envelope_seal(self) -> Self:
        _require_non_blank(self.envelope_digest, "envelope_digest")
        expected_seal = compute_investigation_digest(self.wire())
        if self.envelope_digest != expected_seal:
            raise ValueError("InvestigationPlanV4.envelope_digest 与规范封存摘要不一致。")
        return self


def seal_investigation_plan(payload: Json) -> InvestigationPlanV4:
    """Validate an unsealed investigation body and emit a cryptographically sealed `InvestigationPlanV4`."""
    raw = {k: v for k, v in payload.items() if k != "envelope_digest"}
    body = _InvestigationPlanBody.model_validate(raw)
    body_wire = body.wire()
    seal = compute_investigation_digest(body_wire)
    return InvestigationPlanV4.model_validate({**body_wire, "envelope_digest": seal})


@runtime_checkable
class InvestigationPlanner(Protocol):
    """W1 contract: competing hypothesis ranking, discriminating action selection & redirection."""

    def select_next_action(self, plan: InvestigationPlanV4) -> InvestigationStep | None: ...

    def advance(
        self,
        plan: InvestigationPlanV4,
        *,
        probe_result: LogProbeResult | None = None,
        evidence_refs: list[EvidenceRef] | None = None,
        material_update: MaterialUpdateRecord | None = None,
    ) -> InvestigationPlanV4: ...


@runtime_checkable
class LogEvidenceConnector(Protocol):
    """W2 contract: controlled read-only log probing & 4-condition closed-coverage proof verification."""

    async def probe(
        self,
        binding: LogSourceBinding,
        *,
        subject: str,
        window_start: datetime,
        window_end: datetime,
        known_at: datetime,
        row_budget: int,
    ) -> LogProbeResult: ...

    def verify_coverage(self, proof: LogCoverageProof) -> bool: ...


@runtime_checkable
class InvestigationAgentRunner(Protocol):
    """W3 contract: dual-model autonomous investigation loop with evidence-driven redirection."""

    async def run_autonomous_loop(
        self,
        initial_plan: InvestigationPlanV4,
        *,
        bindings: dict[Key, LogSourceBinding],
        connector: LogEvidenceConnector,
        planner: InvestigationPlanner,
    ) -> InvestigationPlanV4: ...


@runtime_checkable
class KnowledgeAmendmentService(Protocol):
    """W4 contract: selective claim pausing, three-way diff preview & selective invalidation."""

    def preview_three_way_diff(
        self,
        *,
        base_definition: Json,
        local_definition: Json,
        proposal: ModelingAmendmentProposal,
        dependent_record_ids: list[Member],
        unaffected_record_ids: list[Member],
    ) -> KnowledgeDiffPreview: ...
