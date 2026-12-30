"""Bound, read-only event probes. Only a complete, mature read can prove absence."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from string import whitespace

from sqlglot import exp as sql

from app.data import engine
from app.data import tally_readonly as ro

from ..contracts import Json, Refusal, digest, require
from ..tsm.binding import Calendar, FactBinding
from ..tsm.model import Fact
from ..v2_contracts import (
    LogCoverageProof,
    LogEventMatch,
    LogEvidenceConnector,
    LogProbeResult,
    LogSourceBinding,
    compute_log_coverage_digest,
    compute_log_probe_digest,
)
from ..v2_contracts.phase4_investigation import (
    _intersect_spans,
    _merge_spans,
    _span_minutes,
)
from . import database, reader
from .calendar import business_day, instant, instant_key, locate, native_instant
from .executor_v2 import PlanExecutor
from .facts import effective
from .projection import fixed_width_text, storage
from .pushdown import SQL, func


def _columns(binding: LogSourceBinding) -> list[str]:
    names = [
        binding.event_id_column,
        binding.subject_column,
        binding.status_column,
        binding.event_start_column,
        binding.event_end_column,
        binding.known_at_column,
        binding.revision_column,
        binding.cancelled_column,
    ]
    columns = list(dict.fromkeys(c for c in names if c is not None))
    parts = binding.table.split(".")
    require(
        len(parts) <= 2 and all(s.isidentifier() and len(s) <= 128 for s in parts + columns),
        "invalid_identifier",
        "日志表和字段必须是有效标识符。",
    )
    return columns


def _clock(value, calendar: Calendar):
    # Native DATE arrives as ISO text from database._wire. Never strip an
    # offset from a timestamp or compare SQLite ISO strings lexicographically.
    if isinstance(value, str) and len(value) == 10:
        return locate(value, "business_date", calendar)[1].isoformat()
    return value


def _member(b: SQL, name: str, physical: str) -> sql.Expression:
    """Remove CHAR padding before both binary ordering and projection."""
    column = b.col(name)
    if not fixed_width_text(physical):
        return column
    if b.dialect == "mysql":
        # MySQL TRIM accepts only a single substring.
        return func("REGEXP_REPLACE", column, b.bind(f"^[{whitespace}]+|[{whitespace}]+$"), b.bind(""))
    return func("BTRIM" if b.dialect == "postgres" else "TRIM", column, b.bind(whitespace))


async def _scan(
    executor: PlanExecutor, binding: LogSourceBinding, calendar: Calendar, known_at: datetime, row_budget: int
) -> tuple[list[Json], int, bool, str]:
    columns = _columns(binding)
    sid = binding.source_id
    require(
        sid in executor.sources
        and (not binding.snapshot_id or binding.snapshot_id == getattr(executor.sources[sid], "snapshot_id", None)),
        "source_changed",
        "日志来源或指定快照与已授权来源不符。",
    )
    async with executor.snapshot({sid: binding.snapshot_id}, executor.timeout_s) as snapshot:
        if snapshot.budget.remaining is not None:
            row_budget = min(row_budget, snapshot.budget.remaining)
            require(row_budget > 0, "row_budget", "日志读取行数预算已用尽。")
        batch = snapshot.batches[sid]
        dialect = ro.dialect(batch.source)
        require(dialect in {"sqlite", "postgres", "mysql"}, "unsupported_source", "日志来源方言不受支持。")
        types = await database.verify_table(batch, binding.table, set(columns))
        b = SQL(dialect)
        known = binding.known_at_column
        cutoff = instant_key(known_at, calendar)
        failures = []
        if dialect == "sqlite":
            # SQLite stores both instants and local clocks as text.
            local_clock = binding.time_kind == "datetime"
            driver = await engine._driver(batch.checked_connection(sid, dialect))

            def key(value):
                try:
                    return instant_key(_clock(value, calendar), calendar) if value is not None else None
                except Refusal as exc:
                    failures.append(exc)
                    raise

            await driver.create_function("tg_log_known", 1, key, deterministic=True)
            visible = func("TG_LOG_KNOWN", b.col(known)) <= b.bind(cutoff, "timestamp")
        elif storage(types[known]) == "date":
            local_clock = False
            visible = b.col(known) <= b.bind(business_day(known_at, calendar).isoformat(), "date")
        else:
            database.validate_knowledge_type(dialect, types[known])
            visible = b.visible(known, known_at, calendar, types[known])
            local_clock = not native_instant(dialect, types[known])

        # Prioritize missing clocks so even a short read sees them. Order
        # visible chains by the same unpadded identity returned to Python.
        identity = binding.event_id_column
        clocks = {known, binding.event_start_column, binding.event_end_column}
        fields = {c: b.col(c) if c in clocks else _member(b, c, types[c]) for c in columns}
        missing = b.col(known).is_(sql.Null())
        order = [missing.desc(), b.text(fields[identity])]
        if binding.revision_column:
            order.append(fields[binding.revision_column])
        query = sql.select(*fields.values()).from_(b.table(binding.table))
        if local_clock and calendar.zone != "UTC":
            # A later wall time may be ambiguous or nonexistent. Prioritize
            # likely visible rows but validate the entire bounded read in UTC.
            order.insert(1, visible.desc())
        else:
            query = query.where(sql.or_(missing, visible))
        query = query.order_by(*order, b.col(known)).limit(b.bind(row_budget + 1))
        statement = b.statement(query, sid, [binding.binding_id])
        dispatch = reader.V2Dispatch(
            snapshot.batches, min(1, executor.query_budget), function_failures={sid: failures}, meter=executor.meter
        )
        records = []
        scanned = 0
        truncated = False
        known_index = columns.index(known)
        async with dispatch.stream(statement) as cursor:
            async for values in cursor:
                clock = _clock(database._wire(values[known_index], types[known], dialect), calendar)
                is_visible = instant_key(clock, calendar) <= cutoff
                if scanned == row_budget:
                    # The lookahead is metered by the reader, never used as
                    # evidence. Withhold a chain split by the budget boundary.
                    if is_visible:
                        next_id = database._wire(values[0], types[identity], dialect)
                        while records and records[-1]["row"][identity] == next_id:
                            records.pop()
                    truncated = True
                    break
                # Charge every inspected row, even when its clock excludes it from evidence.
                snapshot.budget.take()
                scanned += 1
                if not is_visible:
                    continue
                row = {
                    c: clock if c == known else database._wire(v, types[c], dialect)
                    for c, v in zip(columns, values, strict=True)
                }
                records.append({"row": row, "query_id": statement.statement_digest, "index": len(records)})
    return records, scanned, truncated, statement.statement_digest


def _matches(
    records: list[Json],
    binding: LogSourceBinding,
    calendar: Calendar,
    subject: str,
    start: datetime,
    end: datetime,
    known_at: datetime,
) -> list[LogEventMatch]:
    chain = FactBinding(
        source_id=binding.source_id,
        table=binding.table,
        date_column=binding.event_start_column,
        key=[binding.event_id_column],
        revision=binding.revision_column,
        cancelled=binding.cancelled_column,
        known_at=binding.known_at_column,
    )
    fact = Fact(label="调查记录", grain="事件标识", revision="latest" if chain.revision else "unique")
    roles = {
        status: role
        for role, statuses in (
            ("support", binding.support_statuses),
            ("refute", binding.refute_statuses),
            ("window", binding.window_statuses),
            ("response", binding.response_statuses),
        )
        for status in statuses
    }
    stream = digest([binding.source_id, binding.table, binding.event_id_column])
    events = []
    # Same revision/duplicate/conflict and cancellation rules as select_events.
    for _, source in effective(records, chain, fact, calendar, known_at):
        row = source["row"]
        if row[binding.subject_column] is None or str(row[binding.subject_column]) != subject:
            continue
        a, b = (
            instant(_clock(row[c], calendar), calendar) for c in (binding.event_start_column, binding.event_end_column)
        )
        require(a < b, "event_duration", "事件结束不晚于开始，无法核算暴露时间。")
        a, b = max(a, start), min(b, end, known_at)
        if a >= b:
            continue
        status = row[binding.status_column]
        require(status is not None and str(status).strip(), "missing_event_id", "日志事件缺少状态。")
        events.append(
            LogEventMatch(
                event_id=str(row[binding.event_id_column]),
                stream_digest=stream,
                binding_id=binding.binding_id,
                source_id=binding.source_id,
                source_origin_id=binding.source_origin_id,
                subject=subject,
                status=str(status),
                role=roles.get(str(status), "neutral"),
                start_utc=a,
                end_utc=b,
                known_at_utc=instant(row[binding.known_at_column], calendar),
                coordinate=(source["query_id"], source["index"]),
                revision=str(row[chain.revision]) if chain.revision else None,
            )
        )
        require(len(events) <= 10_000, "investigation_budget", "匹配事件过多，请收窄对象或窗口。")
    return events


def _exposure(events: list[LogEventMatch]) -> str | None:
    support = _merge_spans([(e.start_utc, e.end_utc) for e in events if e.role == "support"])
    if not support:
        return None
    windows = _merge_spans([(e.start_utc, e.end_utc) for e in events if e.role == "window"])
    return str(_span_minutes(_intersect_spans(support, windows) if windows else support))


def _gate(
    *,
    obligation: bool,
    visibility: bool,
    detection: bool,
    truncated: bool,
    watermark: datetime | None,
    known_at: datetime,
    deadline: datetime,
) -> tuple[Json, list[str]]:
    visible = visibility and not truncated
    closed = watermark is not None and watermark >= deadline and known_at >= deadline and not truncated
    gaps = []
    if not obligation:
        gaps.append("[obligation] 缺少事件必须登记的证明。")
    if not visible:
        gaps.append("[visibility] 无法证明所有相关记录均可见。")
    if truncated:
        gaps.append("[truncated] 超过行数预算，读取已截断，无法证明水位闭合。")
    if watermark is None:
        gaps.append("[watermark_missing] 缺少来源独立提供的闭合水位。")
    elif watermark < deadline:
        gaps.append("[watermark_immature] 来源水位尚未达到窗口结束后的迟报截止时点。")
    if known_at < deadline:
        gaps.append("[known_at_immature] 知识时点尚未达到水位闭合所需的迟报截止时点。")
    if not detection:
        gaps.append("[detection_capability] 缺少来源具备事件检测能力的证明。")
    return {
        "obligation_proven": obligation,
        "visibility_proven": visible,
        "closed_watermark_proven": closed,
        "detection_capability_proven": detection,
        "absent_refutation_allowed": obligation and visible and closed and detection and not truncated,
    }, gaps


def verify_coverage(proof: LogCoverageProof) -> bool:
    """Verify integrity even for a genuine proof reporting incomplete coverage."""
    try:
        # Revalidate from fields, since a Pydantic instance may have been mutated.
        cp = LogCoverageProof.model_validate(vars(proof))
        flags, gaps = _gate(
            obligation=cp.obligation_proven,
            visibility=cp.visibility_proven,
            detection=cp.detection_capability_proven,
            truncated=cp.truncated,
            watermark=cp.watermark_utc,
            known_at=cp.known_at,
            deadline=cp.window_end + timedelta(minutes=cp.late_minutes),
        )
        # Explanatory gaps are outside the frozen digest. Reproduce them exactly.
        return cp == proof and cp.gaps == gaps and all(getattr(cp, k) == v for k, v in flags.items())
    except (ValueError, TypeError, OverflowError, AttributeError):
        return False


def verify_probe_offline(probe: LogProbeResult | Json) -> LogProbeResult:
    """Revalidate both frozen seals and this connector's clipping and disclosure rules."""
    try:
        raw = probe.model_dump(warnings="error") if isinstance(probe, LogProbeResult) else probe
        result = LogProbeResult.model_validate(raw)
        cp = result.coverage_proof
        notice = LogProbeResult.model_fields["elapsed_exposure_only_notice"].default
        # Do not let default filling or whitespace normalization undo a change
        # to the supplied receipt before checking its digest.
        require(
            (raw == result.model_dump() or raw == result.wire())
            and verify_coverage(cp)
            and result.elapsed_exposure_only_notice == notice
            and result.overlap_minutes == _exposure(result.events)
            and all(
                cp.window_start <= ev.start_utc < ev.end_utc <= min(cp.window_end, cp.known_at)
                and ev.coordinate[0] == cp.statement_digest
                and ev.coordinate[1] < cp.scanned_rows
                for ev in result.events
            ),
            "replay_proof",
            "日志覆盖证明、事件坐标或暴露时长与封存探测不一致。",
        )
        return result
    except (ValueError, TypeError, OverflowError, AttributeError):
        raise Refusal("replay_proof", "日志探测封存凭据无效。") from None


class ReadOnlyLogConnector(LogEvidenceConnector):
    """Use a server-resolved executor and independent, trusted source watermarks.

    Supply a single watermark for a common log source or a mapping by binding_id.
    A missing watermark stays unknown, including on an empty successful read.
    """

    verify_coverage = staticmethod(verify_coverage)
    verify_probe_offline = staticmethod(verify_probe_offline)

    def __init__(
        self,
        executor: PlanExecutor,
        *,
        calendar: Calendar | None = None,
        watermark_utc: datetime | Mapping[str, datetime] | None = None,
    ):
        self.executor = executor
        self.calendar = calendar or Calendar(zone="UTC")
        self.watermark_utc = watermark_utc

    async def probe(
        self,
        binding: LogSourceBinding,
        *,
        subject: str,
        window_start: datetime,
        window_end: datetime,
        known_at: datetime,
        row_budget: int,
    ) -> LogProbeResult:
        try:
            binding = LogSourceBinding.model_validate(vars(binding))
        except (TypeError, ValueError):
            raise Refusal("invalid_log_binding", "日志来源绑定或状态映射无效。") from None
        require(type(row_budget) is int and 1 <= row_budget <= 200_000, "row_budget", "日志读取行数预算无效。")
        require(
            isinstance(subject, str) and 0 < len(subject) <= 256 and subject == subject.strip(),
            "invalid_subject",
            "日志调查对象标识无效。",
        )
        calendar = self.calendar
        start, end, known = (instant(at, calendar) for at in (window_start, window_end, known_at))
        require(start < end and known >= start, "invalid_window", "日志探测窗口或知识时点无效。")
        try:
            deadline = end + timedelta(minutes=binding.late_minutes)
        except OverflowError:
            raise Refusal("invalid_window", "窗口迟报截止时间溢出。") from None
        mark = self.watermark_utc
        if isinstance(mark, Mapping):
            mark = mark.get(binding.binding_id)
        watermark = instant(mark, calendar) if mark is not None else None

        records, scanned, truncated, statement = await _scan(self.executor, binding, calendar, known, row_budget)
        events = _matches(records, binding, calendar, subject, start, end, known)
        flags, gaps = _gate(
            obligation=binding.obligation_attested,
            visibility=binding.visibility_attested,
            detection=binding.detection_capability_attested,
            truncated=truncated,
            watermark=watermark,
            known_at=known,
            deadline=deadline,
        )
        scope = digest(
            [
                binding.wire(),
                calendar.wire(),
                self.executor.source_pins[binding.source_id],
                self.executor.actor_domain,
                statement,
                subject,
                start.isoformat(),
                end.isoformat(),
                known.isoformat(),
                watermark.isoformat() if watermark is not None else None,
            ]
        )
        coverage = {
            "proof_id": "coverage_" + scope,
            "binding_id": binding.binding_id,
            "source_id": binding.source_id,
            "source_origin_id": binding.source_origin_id,
            "independent_of_fact_sources": binding.independent_of_fact_sources,
            "window_start": start,
            "window_end": end,
            "known_at": known,
            "late_minutes": binding.late_minutes,
            "watermark_utc": watermark,
            "scanned_rows": scanned,
            "matched_events": len(events),
            "support_events": sum(e.role == "support" for e in events),
            "refute_events": sum(e.role == "refute" for e in events),
            "truncated": truncated,
            "statement_digest": statement,
            **flags,
        }
        proof = LogCoverageProof(**coverage, gaps=gaps, proof_digest=compute_log_coverage_digest(**coverage))
        result = {
            "probe_id": "probe_" + scope,
            "binding_id": binding.binding_id,
            "subject": subject,
            "coverage_proof": proof,
            "events": events,
            "support_count": proof.support_events,
            "refute_count": proof.refute_events,
            "overlap_minutes": _exposure(events),
        }
        return LogProbeResult(**result, receipt_digest=compute_log_probe_digest(**result))
