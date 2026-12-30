"""Tenant-scoped platform ledger. The host commits each operation and its audit together."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, time
from typing import TypeVar, get_args
from weakref import WeakValueDictionary

from pydantic import ConfigDict, Field, StrictInt, TypeAdapter, ValidationError
from sqlalchemy import LargeBinary, cast, event, insert, or_, select, text, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.expression import RollbackToSavepointClause

from app.api.deps import Principal
from app.cluster.mutex import advisory_key
from app.db.base import new_id, utcnow
from app.db.models_tally_v5 import TallyAuditEvent, TallyPlatformJob, TallyTenantPolicy

from ..contracts import Contract, Json, Key, Label, Refusal, digest, require
from ..v2_contracts import (
    AuditCategory,
    AuditMetricEvent,
    AuditOutcome,
    IdempotentJobReceipt,
    PlatformJobKind,
    PlatformJobState,
    QuotaLimitCode,
    RefId,
    TenantQuotaDecision,
    TenantQuotaUsage,
    TenantWorkspacePolicy,
    seal_audit_event,
    seal_job_receipt,
    seal_tenant_policy,
)
from . import access

_Sealed = TypeVar("_Sealed", TenantWorkspacePolicy, IdempotentJobReceipt, AuditMetricEvent)
_KEY = TypeAdapter(Key)
_SOURCES = TypeAdapter(list[RefId])
_ACTIVE = ("queued", "running")
_SQLITE_WRITERS: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakValueDictionary()
_ACCESS = ("cross_tenant_denied", "actor_not_allowed", "source_not_allowed")
_PRIVATE = re.compile(
    r"(?<![a-z0-9])(?:sk-|bearer\b|basic\s+\S+|(?:select|insert|delete|update|alter|create|drop|truncate|merge)\b"
    r"|(?:show|describe|desc|explain|call|exec(?:ute)?|pragma|grant|revoke)(?=\s|/\*|\()"
    r"|(?:(?:private|session|access)[\W_]*key|credential|cookie)\b"
    r"|(?:passw(?:or)?d|pwd|(?:access[_ -]?)?token|(?:client[_ -]?)?secret|api[_ -]?key|authorization)\b)"
)
_SENSITIVE_NAMES = {
    "privatekey", "secret", "password", "passwd", "pwd", "token", "apikey", "authorization",
    "credential", "cookie", "accesskey", "clientsecret", "sessionkey", "accesstoken",
}


def _screen(event: AuditMetricEvent) -> None:
    for key, value in event.metadata.items():
        for item in (key, value):
            if isinstance(item, str):
                text = unicodedata.normalize("NFKC", item).casefold()
                name = re.sub(r"[\W_]+", "", text)
                if name in _SENSITIVE_NAMES or access._PRIVATE_TEXT.search(text) or _PRIVATE.search(text):
                    raise Refusal("unsafe_audit_metadata", "审计元数据不得包含凭证、连接信息或查询语句。")


def _verified(model: type[_Sealed], value: _Sealed | Json, code: str) -> _Sealed:
    """The contract checks the SHA-256 seal. Also reject changes erased by normalization/defaults."""
    try:
        result = model.model_validate(value)
        raw = value if isinstance(value, dict) else value.wire()
        if raw != result.wire():
            raise ValueError
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise Refusal(code, "平台原件或摘要不一致。", status=409) from None
    if isinstance(result, AuditMetricEvent):
        _screen(result)
    return result


def verify_platform_receipts_offline(
    *,
    policies: Iterable[TenantWorkspacePolicy | Json] = (),
    jobs: Iterable[IdempotentJobReceipt | Json] = (),
    events: Iterable[AuditMetricEvent | Json] = (),
) -> dict[str, int]:
    """Validate typed or wire receipts without opening an application or business database."""
    counts = {"policies": 0, "jobs": 0, "events": 0}
    for policy in policies:
        _verified(TenantWorkspacePolicy, policy, "policy_corrupt")
        counts["policies"] += 1
    for job in jobs:
        _verified(IdempotentJobReceipt, job, "job_corrupt")
        counts["jobs"] += 1
    for audit in events:
        _verified(AuditMetricEvent, audit, "audit_corrupt")
        counts["events"] += 1
    return counts


def _instant(now: datetime | None) -> datetime:
    try:
        return access.checked_instant(now if now is not None else utcnow()).astimezone(UTC)
    except (AttributeError, ValueError):
        raise Refusal("invalid_timestamp", "必须提供带时区的有效时间。") from None


def _scope_key(value: str) -> str:
    # Do not let MySQL's PAD SPACE comparisons turn a non-canonical key into a match.
    try:
        return _KEY.validate_python(value, strict=True)
    except ValidationError:
        raise Refusal("invalid_scope", "租户或空间标识无效。") from None


def _scope(table, tenant_id: str, space_id: str):
    return (table.tenant_id == _scope_key(tenant_id)) & (table.space_id == _scope_key(space_id))


def _check_request(requested_rows: int, requested_model_calls: int, source_ids: list[str]) -> list[str]:
    require(all(type(n) is int and n >= 0 for n in (requested_rows, requested_model_calls)),
            "invalid_quota_request", "请求行数和模型调用次数必须为非负整数。")
    try:
        sources = _SOURCES.validate_python(source_ids, strict=True)
    except ValidationError:
        raise Refusal("invalid_quota_request", "来源标识无效。") from None
    require(sources == source_ids and all("\x00" not in sid for sid in sources),
            "invalid_quota_request", "来源标识无效。")
    return sources


def _access_limits(
    policy: TenantWorkspacePolicy, actor_id: str, source_ids: list[str], caller_tenant_id: str | None,
) -> list[QuotaLimitCode]:
    limits: list[QuotaLimitCode] = []
    if caller_tenant_id is not None and caller_tenant_id != policy.tenant_id:
        limits.append("cross_tenant_denied")
    if actor_id not in policy.allowed_actor_ids:
        limits.append("actor_not_allowed")
    if any(sid not in policy.allowed_source_ids for sid in source_ids):
        limits.append("source_not_allowed")
    return limits


def _clear_sqlite_savepoint_state(info: dict) -> None:
    info.update(sqlite_outer_guarded=False, sqlite_deferred_outer=False, sqlite_dirty=False, sqlite_sp_depth=0)


def _reset_sqlite_transaction(conn: Connection) -> None:
    if conn.dialect.name == "sqlite" and not conn.invalidated:
        _clear_sqlite_savepoint_state(conn.info)


def _reset_sqlite_connection(_driver, record, _reset_state) -> None:
    # Pool reset gets a DBAPI connection without a SQLAlchemy dialect.
    if record is not None and "sqlite_outer_guarded" in record.info:
        _clear_sqlite_savepoint_state(record.info)


def _begin_before_savepoint(conn: Connection, _name: str | None) -> None:
    if conn.dialect.name != "sqlite":
        return
    # SQLite's legacy driver can issue a SAVEPOINT with no physical outer transaction.
    # Releasing such a savepoint would commit the caller's writes.
    info = conn.info
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")
        info.update(sqlite_outer_guarded=True, sqlite_deferred_outer=True, sqlite_dirty=False, sqlite_sp_depth=1)
    elif info.get("sqlite_deferred_outer"):
        info["sqlite_sp_depth"] += 1
    elif not conn.in_nested_transaction():
        # A physical transaction predating the first savepoint protects its writes.
        # A deeper savepoint cannot establish that an earlier, unseen one was safe.
        info["sqlite_outer_guarded"] = True


def _track_sqlite_writes(conn: Connection, _cursor, statement: str, *_args) -> None:
    if conn.dialect.name != "sqlite":
        return
    info = conn.info
    if info.get("sqlite_dirty") and info.get("sqlite_outer_guarded"):
        return
    sql = statement.lstrip()[:24].upper()
    if sql.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER")):
        if not conn.in_nested_transaction():
            info["sqlite_outer_guarded"] = True
        info["sqlite_dirty"] = True
    # Treat unfamiliar statements inside our BEGIN conservatively too. A write can
    # start with a comment or a WITH clause.
    elif info.get("sqlite_deferred_outer") and not sql.startswith(
        ("SELECT", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")
    ):
        info["sqlite_dirty"] = True


def _release_sqlite_snapshot(conn: Connection, _cursor, statement: str, _params, context, _many) -> None:
    if conn.dialect.name != "sqlite":
        return
    info = conn.info
    if not info.get("sqlite_deferred_outer"):
        return
    # SQLAlchemy ends a rolled-back nested transaction with ROLLBACK TO alone.
    # A manually issued ROLLBACK TO can still be followed by a RELEASE.
    if not statement.lstrip().upper().startswith("RELEASE SAVEPOINT") and not isinstance(
        getattr(context.compiled, "statement", None), RollbackToSavepointClause
    ):
        return
    info["sqlite_sp_depth"] = max(0, info["sqlite_sp_depth"] - 1)
    if info["sqlite_sp_depth"] == 0 and not info["sqlite_dirty"]:
        # Release only our empty BEGIN. A lingering reader can block a writer or keep
        # a stale WAL snapshot. Leave the caller's SQLAlchemy transaction in place.
        _clear_sqlite_savepoint_state(info)
        conn.exec_driver_sql("ROLLBACK")


def _install_sqlite_savepoint_guard() -> None:
    # A data-directory rebind replaces the engine before a service can see its first savepoint.
    if event.contains(Engine, "savepoint", _begin_before_savepoint):
        return
    event.listen(Engine, "savepoint", _begin_before_savepoint)
    event.listen(Engine, "before_cursor_execute", _track_sqlite_writes)
    event.listen(Engine, "after_cursor_execute", _release_sqlite_snapshot)
    event.listen(Engine, "commit", _reset_sqlite_transaction)
    event.listen(Engine, "rollback", _reset_sqlite_transaction)
    event.listen(Engine, "reset", _reset_sqlite_connection)


_install_sqlite_savepoint_guard()


async def _ensure_sqlite_begin(session: AsyncSession) -> None:
    """Require a physical outer transaction before writing under a SQLite savepoint."""
    if session.get_bind().dialect.name != "sqlite" or not session.in_transaction():
        return
    conn = await session.connection()
    if session.in_nested_transaction():
        # A savepoint opened before this module loaded cannot be retrofitted with a BEGIN.
        require(conn.info.get("sqlite_outer_guarded"), "unsafe_nested_transaction",
                "SQLite 嵌套保存点缺少受保护的外层物理事务，拒绝写入以避免释放保存点时提前提交。", status=409)
        return
    raw = await conn.get_raw_connection()
    if not raw.driver_connection.in_transaction:
        await conn.exec_driver_sql("BEGIN")


async def _sqlite_writer(session: AsyncSession, scope) -> None:
    if session.in_nested_transaction():
        await _ensure_sqlite_begin(session)
    # SQLite ignores FOR UPDATE. Acquire its writer slot before taking the process mutex:
    # a caller may already hold this slot because of a quota preview's audit insert.
    stmt = update(TallyTenantPolicy).where(scope).values(updated_at=TallyTenantPolicy.updated_at)
    await session.execute(stmt.execution_options(synchronize_session=False))


@asynccontextmanager
async def _admission_lock(
    session: AsyncSession, tenant_id: str, space_id: str, *, creating_policy: bool = False,
) -> AsyncIterator[None]:
    """Take the transaction's first ledger lock on the caller's connection for every mutation."""
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        await _sqlite_writer(session, _scope(TallyTenantPolicy, tenant_id, space_id))
        async with _SQLITE_WRITERS.setdefault(asyncio.get_running_loop(), asyncio.Lock()):
            yield
        return
    if dialect == "postgresql":
        key = advisory_key("tally-platform:" + digest([tenant_id, space_id]))
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
    elif dialect == "mysql":
        # All workspaces share the empty jobs index gap. Serialize on a real policy PK
        # before any scoped locking read, including those following a quota preview.
        first = select(TallyTenantPolicy.id).order_by(TallyTenantPolicy.id.asc()).limit(1)
        with session.no_autoflush:
            # Two first-ever inserts must compete on uniqueness, without locking the empty gap.
            if not creating_policy or await session.scalar(first) is not None:
                await session.scalar(first.with_for_update())
    yield


class SqlTenantPlatformService:
    """All ledger changes and their audit events belong to the caller's transaction."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self._dialect = session.get_bind().dialect.name

    def _columns(self, table, value: _Sealed) -> Json:
        """Project the sealed fields duplicated in the SQL indexes and ledger columns."""
        columns = {}
        for column in table.__table__.columns:
            name = column.key
            if name in type(value).model_fields:
                field = getattr(value, name)
                # MySQL DATETIME(0) rounds, possibly into the next UTC day. Keep full precision in body.
                if self._dialect == "mysql" and isinstance(field, datetime):
                    field = field.astimezone(UTC).replace(microsecond=0)
                columns[name] = field
        return columns

    def _read(self, row, model: type[_Sealed], code: str) -> _Sealed:
        value = _verified(model, row.body, code)
        require(all(getattr(row, name) == field for name, field in self._columns(type(row), value).items()),
                code, "平台索引与封存原件不一致。", status=409)
        return value

    async def _policy(self, tenant_id: str, space_id: str, *, lock: bool) -> TenantWorkspacePolicy | None:
        scope = _scope(TallyTenantPolicy, tenant_id, space_id)
        stmt = select(TallyTenantPolicy).where(scope).execution_options(populate_existing=True)
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        return self._read(row, TenantWorkspacePolicy, "policy_corrupt") if row else None

    async def upsert_policy(
        self, policy: TenantWorkspacePolicy, *, actor_id: str = "system", require_grant: bool = False,
    ) -> TenantWorkspacePolicy:
        await _ensure_sqlite_begin(self.session)
        policy = _verified(TenantWorkspacePolicy, policy, "policy_corrupt")
        tenant_id, space_id = policy.tenant_id, policy.space_id
        creating = policy.revision == 1
        async with _admission_lock(self.session, tenant_id, space_id, creating_policy=creating):
            previous = await self._policy(tenant_id, space_id, lock=not creating)
            if require_grant and previous and not creating:
                require(actor_id in previous.allowed_actor_ids, "actor_not_allowed", "无权修改该租户策略。", status=403)
            expected = previous.revision + 1 if previous else 1
            require(policy.revision == expected, "policy_revision_conflict", "租户策略修订号不连续。", status=409)
            fields = dict(self._columns(TallyTenantPolicy, policy), actor_id=actor_id, body=policy.wire())
            if previous:
                scope = _scope(TallyTenantPolicy, tenant_id, space_id)
                await self.session.execute(update(TallyTenantPolicy).where(scope).values(**fields))
            else:
                try:
                    async with self.session.begin_nested():
                        self.session.add(TallyTenantPolicy(**fields))
                except IntegrityError:
                    raise Refusal("policy_revision_conflict", "租户策略已存在。", status=409) from None
            await self._emit(tenant_id, space_id, actor_id, "quota", "upsert_policy", "succeeded",
                             utcnow(), metadata={"revision": policy.revision})
            return policy

    async def get_policy(self, tenant_id: str, space_id: str) -> TenantWorkspacePolicy | None:
        return await self._policy(tenant_id, space_id, lock=False)

    async def list_policies(
        self, *, tenant_id: str | None = None, space_id: str | None = None
    ) -> list[TenantWorkspacePolicy]:
        stmt = select(TallyTenantPolicy).order_by(TallyTenantPolicy.tenant_id, TallyTenantPolicy.space_id)
        if tenant_id is not None:
            stmt = stmt.where(TallyTenantPolicy.tenant_id == _scope_key(tenant_id))
        if space_id is not None:
            stmt = stmt.where(TallyTenantPolicy.space_id == _scope_key(space_id))
        rows = await self.session.scalars(stmt.execution_options(populate_existing=True))
        return [self._read(row, TenantWorkspacePolicy, "policy_corrupt") for row in rows]

    async def record_audit(self, event: AuditMetricEvent) -> AuditMetricEvent:
        await _ensure_sqlite_begin(self.session)
        event = _verified(AuditMetricEvent, event, "audit_corrupt")
        stmt = insert(TallyAuditEvent).values(**self._columns(TallyAuditEvent, event), body=event.wire())
        await self.session.execute(stmt.execution_options(autoflush=False))
        return event

    async def _emit(
        self, tenant_id: str, space_id: str, actor_id: str, category: AuditCategory, action: str,
        outcome: AuditOutcome, now: datetime, **metrics,
    ) -> None:
        await self.record_audit(seal_audit_event(
            event_id="evt_" + new_id(), tenant_id=tenant_id, space_id=space_id, actor_id=actor_id,
            surface="gateway_mcp_a2a", category=category, action=action, outcome=outcome,
            recorded_at=now, **metrics,
        ))

    async def list_audit_events(
        self, tenant_id: str, space_id: str, *, limit: int = 100
    ) -> list[AuditMetricEvent]:
        require(type(limit) is int and limit >= 0, "invalid_limit", "条数必须是非负整数。")
        stmt = (select(TallyAuditEvent).where(_scope(TallyAuditEvent, tenant_id, space_id))
                .order_by(TallyAuditEvent.recorded_at.desc(), TallyAuditEvent.event_id.desc()).limit(limit))
        if self._dialect == "sqlite":
            # Scope and order in SQL, but defer every TEXT/JSON/datetime decode until guarded.
            columns = [cast(col, LargeBinary).label(col.key) for col in TallyAuditEvent.__table__.columns]
            raw = await self.session.execute(stmt.with_only_columns(*columns))
            rows = []
            for values in raw.mappings():
                try:
                    fields = {key: bytes(value).decode("utf-8") for key, value in values.items()}
                    fields["body"] = json.loads(fields["body"])
                    for key in ("recorded_at", "created_at"):
                        stamp = datetime.fromisoformat(fields[key])
                        fields[key] = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
                except (ValueError, TypeError, RecursionError, OverflowError):
                    raise Refusal("audit_corrupt", "平台原件或摘要不一致。", status=409) from None
                rows.append(TallyAuditEvent(**fields))
        else:
            rows = await self.session.scalars(stmt.execution_options(populate_existing=True))
        return [self._read(row, AuditMetricEvent, "audit_corrupt") for row in rows]

    async def _usage(
        self, policy: TenantWorkspacePolicy, now: datetime, requested_rows: int, *, lock: bool = False,
    ) -> TenantQuotaUsage:
        day = now.date()
        during_day = TallyPlatformJob.created_at.between(
            datetime.combine(day, time.min, UTC), datetime.combine(day, time.max, UTC)
        )
        stmt = select(TallyPlatformJob).where(
            _scope(TallyPlatformJob, policy.tenant_id, policy.space_id),
            or_(TallyPlatformJob.state.in_(_ACTIVE), during_day),
        )
        if lock and self._dialect == "mysql":
            # A consistent read might still see an older REPEATABLE READ snapshot after the policy lock.
            stmt = stmt.with_for_update()
        active = queries = calls = 0
        # Stream the scoped ledger to check both the seal and metering columns before trusting counts.
        rows = await self.session.stream_scalars(stmt.execution_options(populate_existing=True, yield_per=256))
        try:
            async for row in rows:
                job = self._read(row, IdempotentJobReceipt, "job_corrupt")
                active += int(job.state in _ACTIVE)
                if job.created_at.astimezone(UTC).date() == day:
                    queries += job.queries_charged
                    calls += job.model_calls_charged
        finally:
            await rows.close()
        return TenantQuotaUsage(
            tenant_id=policy.tenant_id, space_id=policy.space_id, day_utc=day.isoformat(), active_jobs=active,
            daily_queries_used=queries, daily_model_calls_used=calls, requested_rows=requested_rows,
        )

    async def _decide(
        self, policy: TenantWorkspacePolicy, actor_id: str, source_ids: list[str],
        requested_rows: int, requested_model_calls: int, caller_tenant_id: str | None, now: datetime,
        *, lock: bool = False,
    ) -> TenantQuotaDecision:
        usage = await self._usage(policy, now, requested_rows, lock=lock)
        limits = _access_limits(policy, actor_id, source_ids, caller_tenant_id)
        if usage.active_jobs >= policy.max_concurrent_jobs:
            limits.append("max_concurrent_jobs")
        if usage.daily_queries_used + 1 > policy.max_daily_queries:
            limits.append("max_daily_queries")
        if requested_rows > policy.max_rows_per_query:
            limits.append("max_rows_per_query")
        if usage.daily_model_calls_used + requested_model_calls > policy.max_model_calls_per_day:
            limits.append("max_model_calls_per_day")
        decision = TenantQuotaDecision(
            tenant_id=policy.tenant_id, space_id=policy.space_id, allowed=not limits,
            violated_limits=limits, policy_digest=policy.policy_digest, usage=usage,
        )
        first = limits[0] if limits else None
        await self._emit(
            policy.tenant_id, policy.space_id, actor_id, "access_denied" if first in _ACCESS else "quota",
            "check_quota", "refused" if limits else "allowed", now, refusal_code=first,
            metadata={"revision": policy.revision, "active_jobs": usage.active_jobs},
        )
        return decision

    async def check_quota(
        self, *, tenant_id: str, space_id: str, actor_id: str, source_ids: list[str],
        requested_rows: int = 0, requested_model_calls: int = 0, caller_tenant_id: str | None = None,
        now: datetime | None = None,
    ) -> TenantQuotaDecision:
        sources = _check_request(requested_rows, requested_model_calls, source_ids)
        # A preview is observational. Its audit insert must not flush pending policy or job writes.
        with self.session.no_autoflush:
            policy = await self.get_policy(tenant_id, space_id)
            if policy is None:
                raise Refusal("unknown_tenant_policy", "租户空间策略不存在。", status=404)
            return await self._decide(policy, actor_id, sources, requested_rows, requested_model_calls,
                                      caller_tenant_id, _instant(now))

    async def _job(
        self, tenant_id: str, space_id: str, *criteria, lock: bool, shared: bool = False,
    ) -> IdempotentJobReceipt | None:
        stmt = select(TallyPlatformJob).where(_scope(TallyPlatformJob, tenant_id, space_id), *criteria)
        if lock:
            stmt = stmt.with_for_update(read=shared)
        row = await self.session.scalar(stmt.execution_options(populate_existing=True))
        return self._read(row, IdempotentJobReceipt, "job_corrupt") if row else None

    async def get_job(self, tenant_id: str, space_id: str, job_id: str) -> IdempotentJobReceipt:
        job = await self._job(tenant_id, space_id, TallyPlatformJob.job_id == job_id, lock=False)
        if job is None or job.job_id != job_id:
            raise Refusal("unknown_job", "任务不存在或不可用。", status=404)
        return job

    async def list_jobs(self, tenant_id: str, space_id: str) -> list[IdempotentJobReceipt]:
        stmt = (select(TallyPlatformJob).where(_scope(TallyPlatformJob, tenant_id, space_id))
                .order_by(TallyPlatformJob.created_at.desc(), TallyPlatformJob.job_id.desc()))
        rows = await self.session.scalars(stmt.execution_options(populate_existing=True))
        return [self._read(row, IdempotentJobReceipt, "job_corrupt") for row in rows]

    @staticmethod
    def _retry(job: IdempotentJobReceipt, request_digest: str) -> IdempotentJobReceipt:
        require(job.request_digest == request_digest, "idempotency_conflict",
                "相同操作编号已用于不同请求。", status=409)
        return seal_job_receipt(**(job.wire() | {"deduplicated": True}))

    async def reserve_job(
        self, *, tenant_id: str, space_id: str, actor_id: str, kind: PlatformJobKind,
        idempotency_key: str, request_digest: str, requested_rows: int = 0, requested_model_calls: int = 0,
        source_ids: list[str] | None = None, now: datetime | None = None, caller_tenant_id: str | None = None,
        require_policy: bool = False,
    ) -> IdempotentJobReceipt:
        await _ensure_sqlite_begin(self.session)
        sources = _check_request(requested_rows, requested_model_calls, [] if source_ids is None else source_ids)
        require(kind in get_args(PlatformJobKind) and isinstance(idempotency_key, str)
                and idempotency_key == idempotency_key.strip() and "\x00" not in idempotency_key,
                "invalid_job_request", "任务类型或操作编号无效。")

        async with _admission_lock(self.session, tenant_id, space_id):
            # Locking reads see committed changes even after an earlier REPEATABLE READ snapshot.
            policy = await self._policy(tenant_id, space_id, lock=True)
            if policy is None and require_policy:
                raise Refusal("unknown_tenant_policy", "租户空间策略不存在。", status=404)
            denied = _access_limits(policy, actor_id, sources, caller_tenant_id) if policy else []
            if policy is None and caller_tenant_id is not None and caller_tenant_id != tenant_id:
                denied.append("cross_tenant_denied")
            if denied:
                await self._emit(tenant_id, space_id, actor_id, "access_denied", "check_quota", "refused",
                                 _instant(now), refusal_code=denied[0])
                raise Refusal(denied[0], "无权在该租户空间执行任务。", status=403)

            key = (TallyPlatformJob.kind == kind, TallyPlatformJob.idempotency_key == idempotency_key)
            # Without an anchor row, competing unmanaged inserts rely on the unique key.
            previous = await self._job(tenant_id, space_id, *key, lock=policy is not None)
            if previous:
                return self._retry(previous, request_digest)

            stamp = _instant(now)
            # Hold one query and the requested calls during execution. Settlement replaces these counters once.
            try:
                job = seal_job_receipt(
                    job_id="job_" + new_id(), tenant_id=tenant_id, space_id=space_id, actor_id=actor_id,
                    kind=kind, idempotency_key=idempotency_key, request_digest=request_digest, state="queued",
                    queries_charged=1, model_calls_charged=requested_model_calls, created_at=stamp, updated_at=stamp,
                )
            except ValidationError:
                raise Refusal("invalid_job_request", "任务参数无效。") from None
            if policy:
                decision = await self._decide(policy, actor_id, sources, requested_rows,
                                               requested_model_calls, caller_tenant_id, stamp, lock=True)
                if not decision.allowed:
                    raise Refusal(decision.violated_limits[0], "任务未通过租户配额检查。", status=429)

            # InnoDB rolls back duplicate statements itself and drops every savepoint on deadlock.
            # Use a Core insert so a MySQL duplicate leaves the caller's session usable for the re-read.
            values = self._columns(TallyPlatformJob, job)
            savepoint = nullcontext() if self._dialect == "mysql" else self.session.begin_nested()
            try:
                async with savepoint:
                    await self.session.execute(insert(TallyPlatformJob).values(**values, body=job.wire()))
            except IntegrityError:
                # Read the winner outside the stale snapshot. InnoDB duplicate inserts already
                # hold shared locks on this key, so concurrent retries must avoid lock upgrades.
                previous = await self._job(tenant_id, space_id, *key, lock=True, shared=True)
                if previous is None:
                    raise
                return self._retry(previous, request_digest)
            await self._emit(tenant_id, space_id, actor_id, "job", "reserve_job", "succeeded", stamp,
                             metadata={"job_id": job.job_id, "kind": kind})
            return job

    async def _check_settlement(
        self, policy: TenantWorkspacePolicy, held: IdempotentJobReceipt, final: IdempotentJobReceipt,
    ) -> None:
        """A larger final charge must still fit the budget for the original UTC day."""
        require(final.rows_charged <= policy.max_rows_per_query, "max_rows_per_query",
                "任务行数超出配额。", status=429)
        extra_queries = final.queries_charged - held.queries_charged
        extra_calls = final.model_calls_charged - held.model_calls_charged
        if extra_queries > 0 or extra_calls > 0:
            usage = await self._usage(policy, held.created_at.astimezone(UTC), 0, lock=True)
            require(extra_queries <= 0 or usage.daily_queries_used + extra_queries <= policy.max_daily_queries,
                    "max_daily_queries", "当日查询次数超出配额。", status=429)
            require(extra_calls <= 0 or usage.daily_model_calls_used + extra_calls <= policy.max_model_calls_per_day,
                    "max_model_calls_per_day", "当日模型调用次数超出配额。", status=429)

    async def _transition(
        self, tenant_id: str, space_id: str, job_id: str, state: PlatformJobState, now: datetime | None,
        *, actor_id: str | None = None, require_owner: bool = False, **changes,
    ) -> IdempotentJobReceipt:
        await _ensure_sqlite_begin(self.session)
        async with _admission_lock(self.session, tenant_id, space_id):
            policy = await self._policy(tenant_id, space_id, lock=True)
            if require_owner:
                require(policy is not None and actor_id in policy.allowed_actor_ids,
                        "unknown_job", "任务不存在或不可用。", status=404)
            previous = await self._job(tenant_id, space_id, TallyPlatformJob.job_id == job_id, lock=True)
            if previous is None or previous.job_id != job_id or (require_owner and previous.actor_id != actor_id):
                raise Refusal("unknown_job", "任务不存在或不可用。", status=404)
            if state == previous.state == "cancelled":
                return previous
            require(previous.state in _ACTIVE and (state != "running" or previous.state == "queued"),
                    "job_state_conflict", "当前任务状态不允许此操作。", status=409)
            stamp = _instant(now)
            require(stamp >= previous.updated_at, "invalid_timestamp", "任务时间不能倒退。")
            if state == "cancelled":
                changes["cancelled_at"] = stamp
            if state in ("failed", "cancelled"):
                changes.update(queries_charged=0, model_calls_charged=0)
            try:
                job = seal_job_receipt(**(previous.wire() | changes | {"state": state, "updated_at": stamp}))
            except ValidationError:
                raise Refusal("invalid_job_request", "任务结果、计量或状态参数无效。") from None
            if state == "succeeded" and policy:
                await self._check_settlement(policy, previous, job)

            stmt = update(TallyPlatformJob).where(
                _scope(TallyPlatformJob, tenant_id, space_id), TallyPlatformJob.job_id == job_id,
                TallyPlatformJob.receipt_digest == previous.receipt_digest,
            ).values(**self._columns(TallyPlatformJob, job), body=job.wire())
            result = await self.session.execute(stmt.execution_options(synchronize_session=False))
            require(result.rowcount == 1, "job_state_conflict", "任务状态已变化。", status=409)
            action = {"running": "start_job", "succeeded": "complete_job",
                      "failed": "fail_job", "cancelled": "cancel_job"}
            await self._emit(
                tenant_id, space_id, actor_id or job.actor_id, "job", action[state],
                "succeeded" if state == "running" else state, stamp,
                queries_count=job.queries_charged if state == "succeeded" else 0,
                rows_count=job.rows_charged if state == "succeeded" else 0,
                model_calls_count=job.model_calls_charged if state == "succeeded" else 0,
                metadata={"job_id": job_id, "kind": job.kind},
            )
            return job

    async def start_job(
        self, *, tenant_id: str, space_id: str, job_id: str, now: datetime | None = None,
    ) -> IdempotentJobReceipt:
        return await self._transition(tenant_id, space_id, job_id, "running", now)

    async def complete_job(
        self, *, tenant_id: str, space_id: str, job_id: str, result_record_id: str,
        queries_charged: int = 1, rows_charged: int = 0, model_calls_charged: int = 0,
        now: datetime | None = None,
    ) -> IdempotentJobReceipt:
        return await self._transition(
            tenant_id, space_id, job_id, "succeeded", now, result_record_id=result_record_id,
            queries_charged=queries_charged, rows_charged=rows_charged, model_calls_charged=model_calls_charged,
        )

    async def fail_job(
        self, *, tenant_id: str, space_id: str, job_id: str, failure_code: str, now: datetime | None = None,
    ) -> IdempotentJobReceipt:
        return await self._transition(tenant_id, space_id, job_id, "failed", now, failure_code=failure_code)

    async def cancel_job(
        self, *, tenant_id: str, space_id: str, job_id: str, reason: str,
        now: datetime | None = None, actor_id: str | None = None, require_owner: bool = False,
    ) -> IdempotentJobReceipt:
        """Repeated cancellation returns the first sealed receipt, preserving the original reason and time."""
        return await self._transition(tenant_id, space_id, job_id, "cancelled", now,
                                      actor_id=actor_id, require_owner=require_owner, cancel_reason=reason)


class _Scope(Contract):
    model_config = ConfigDict(str_strip_whitespace=False)
    tenant_id: Key
    space_id: Key


class _QuotaRequest(_Scope):
    source_ids: list[str] = Field(default_factory=list)
    requested_rows: StrictInt = 0
    requested_model_calls: StrictInt = 0
    caller_tenant_id: str | None = None


class _Reservation(_QuotaRequest):
    kind: PlatformJobKind
    idempotency_key: str
    request_digest: str


class _Cancellation(_Scope):
    reason: Label


_Request = TypeVar("_Request", bound=_Scope)


def _request(model: type[_Request], p: Principal, data: Json) -> _Request:
    fields = dict(data)
    actor = access.identity(p)
    require(fields.pop("actor_id", actor) == actor, "actor_not_allowed", "请求主体与登录身份不符。", status=403)
    try:
        return model.model_validate(fields)
    except ValidationError:
        raise Refusal("invalid_platform_request", "租户空间或任务参数无效。") from None


async def upsert_tenant_policy(s: AsyncSession, p: Principal, data: Json) -> Json:
    await access.validate_actor(s, p)
    access.manager(p)
    try:
        policy = (TenantWorkspacePolicy.model_validate(data) if "policy_digest" in data
                  else seal_tenant_policy(**data))
    except ValidationError:
        raise Refusal("invalid_tenant_policy", "租户策略或摘要无效。") from None
    saved = await SqlTenantPlatformService(s).upsert_policy(
        policy, actor_id=access.identity(p), require_grant=not p.at_least("admin"),
    )
    await s.commit()
    return saved.wire()


async def list_tenant_policies(
    s: AsyncSession, p: Principal, *, tenant_id: str | None = None, space_id: str | None = None,
) -> list[Json]:
    await access.validate_actor(s, p)
    actor = access.identity(p)
    policies = await SqlTenantPlatformService(s).list_policies(tenant_id=tenant_id, space_id=space_id)
    return [policy.wire() for policy in policies if p.at_least("admin") or actor in policy.allowed_actor_ids]


async def check_tenant_quota(s: AsyncSession, p: Principal, data: Json) -> Json:
    await access.validate_actor(s, p)
    request = _request(_QuotaRequest, p, data)
    decision = await SqlTenantPlatformService(s).check_quota(actor_id=access.identity(p), **request.wire())
    await s.commit()
    # A denied outsider must not learn the workspace's usage or policy digest.
    if "cross_tenant_denied" in decision.violated_limits or (
        "actor_not_allowed" in decision.violated_limits and not p.at_least("admin")
    ):
        raise Refusal(decision.violated_limits[0], "无权访问该租户空间。", status=403)
    return decision.wire()


async def reserve_platform_job(s: AsyncSession, p: Principal, data: Json) -> Json:
    await access.validate_actor(s, p)
    request = _request(_Reservation, p, data)
    actor = access.identity(p)
    try:
        job = await SqlTenantPlatformService(s).reserve_job(actor_id=actor, require_policy=True, **request.wire())
    except Refusal as exc:
        if exc.status in (403, 429):
            await s.commit()  # Persist the refusal event.
        raise
    require(job.actor_id == actor or p.at_least("admin"), "unknown_job", "任务不存在或不可用。", status=404)
    await s.commit()
    return job.wire()


async def cancel_platform_job(s: AsyncSession, p: Principal, job_id: str, data: Json) -> Json:
    await access.validate_actor(s, p)
    request = _request(_Cancellation, p, data)
    job = await SqlTenantPlatformService(s).cancel_job(
        job_id=job_id, actor_id=access.identity(p), require_owner=not p.at_least("admin"), **request.wire(),
    )
    await s.commit()
    return job.wire()


async def list_platform_audit(
    s: AsyncSession, p: Principal, *, tenant_id: str, space_id: str, limit: int = 100,
) -> list[Json]:
    await access.validate_actor(s, p)
    service = SqlTenantPlatformService(s)
    if not p.at_least("admin"):
        policy = await service.get_policy(tenant_id, space_id)
        require(policy and access.identity(p) in policy.allowed_actor_ids,
                "actor_not_allowed", "无权读取该租户空间的审计记录。", status=403)
    events = await service.list_audit_events(tenant_id, space_id, limit=limit)
    return [event.wire() for event in events]
